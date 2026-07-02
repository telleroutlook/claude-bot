#!/usr/bin/env python3
"""
Tests for the secret-argument security scanner (issue #170).

Verifies the scanner:
  1. Flags Python that passes a secret via a CLI flag (--token $T) or places a
     credential-named variable directly in a subprocess command list.
  2. Flags shell that passes a credential via --token/--password, sshpass -p,
     printenv, or set -x.
  3. Does NOT flag the secure pattern (token via env=, token-count variables,
     mkdir -p, set -a, --repo/--base flags).
  4. Passes on the real repository sources (no false positives on the codebase
     the lint is meant to gate in CI).
"""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# bin/ is not a package — load the scanner by file path.
_SCAN_PATH = REPO_ROOT / "bin" / "secret_arg_scan.py"
_spec = importlib.util.spec_from_file_location("secret_arg_scan", _SCAN_PATH)
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)


def _run(snippet: str, suffix: str) -> int:
    """Write snippet to a temp file, scan it, return exit code (0 clean, 1 bad)."""
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / f"probe{suffix}"
        p.write_text(snippet, encoding="utf-8")
        return scan.main([str(p)])


# ---------------------------------------------------------------------------
# Python detection
# ---------------------------------------------------------------------------

class TestPythonDetection(unittest.TestCase):
    def test_flags_token_flag_with_variable_value(self):
        code = (
            "import subprocess\n"
            "def bad():\n"
            "    token = 'ghp_xxx'\n"
            "    subprocess.run(['gh', 'auth', 'login', '--token', token])\n"
        )
        self.assertEqual(1, _run(code, ".py"))

    def test_flags_password_flag_with_fstring_value(self):
        code = (
            "import subprocess\n"
            "subprocess.run(['mysql', '-u', 'root', '--password', f'{pw}'])\n"
        )
        self.assertEqual(1, _run(code, ".py"))

    def test_flags_api_key_flag_with_call_value(self):
        code = (
            "import subprocess\n"
            "subprocess.run(['tool', '--api-key', get_key()])\n"
        )
        self.assertEqual(1, _run(code, ".py"))

    def test_flags_bare_secret_named_variable_in_argv(self):
        code = (
            "import subprocess\n"
            "gh_token = 'ghp_xxx'\n"
            "subprocess.run(['git', 'clone', gh_token])\n"
        )
        self.assertEqual(1, _run(code, ".py"))

    def test_flags_subprocess_alias(self):
        # `import subprocess as _sp` is used in git_ops._preinstall_deps.
        code = (
            "import subprocess as _sp\n"
            "_sp.run(['x', '--token', secret])\n"
        )
        self.assertEqual(1, _run(code, ".py"))

    def test_flags_all_subprocess_call_forms(self):
        for call in ("run", "Popen", "check_output", "call", "check_call"):
            code = (
                "import subprocess\n"
                f"subprocess.{call}(['x', '--password', pw])\n"
            )
            with self.subTest(call=call):
                self.assertEqual(1, _run(code, ".py"))


class TestPythonClean(unittest.TestCase):
    def test_allows_token_via_env(self):
        # The secure pattern the whole codebase uses: token in env, not argv.
        code = (
            "import os, subprocess\n"
            "env = os.environ.copy()\n"
            "env['GH_TOKEN'] = token\n"
            "subprocess.run(['gh', 'issue', 'view', str(num), '--repo', repo], env=env)\n"
        )
        self.assertEqual(0, _run(code, ".py"))

    def test_ignores_token_count_variables(self):
        code = (
            "import subprocess\n"
            "subprocess.run(['notify', '--tokens', '0'])\n"  # literal value OK
        )
        self.assertEqual(0, _run(code, ".py"))

    def test_ignores_benign_flags(self):
        code = (
            "import subprocess\n"
            "subprocess.run(['gh', 'pr', 'create', '--base', base_branch, "
            "'--head', branch, '--title', title])\n"
        )
        self.assertEqual(0, _run(code, ".py"))

    def test_ignores_non_literal_command(self):
        # subprocess.run(args) — args not statically knowable; must not crash.
        code = (
            "import subprocess\n"
            "args = ['x']\n"
            "subprocess.run(args)\n"
        )
        self.assertEqual(0, _run(code, ".py"))

    def test_key_alone_not_flagged(self):
        # `key` is too generic (dict key / loop var) — must not trip the rule.
        code = (
            "import subprocess\n"
            "subprocess.run(['echo', key])\n"
        )
        self.assertEqual(0, _run(code, ".py"))


# ---------------------------------------------------------------------------
# Shell detection
# ---------------------------------------------------------------------------

class TestShellDetection(unittest.TestCase):
    def test_flags_token_flag_with_var(self):
        self.assertEqual(1, _run('gh auth login --token "$GH_TOKEN"\n', ".sh"))

    def test_flags_password_inline_equals(self):
        self.assertEqual(1, _run("curl --password=$PW https://x\n", ".sh"))

    def test_flags_sshpass_short_p(self):
        self.assertEqual(1, _run("sshpass -p $PASSWORD scp f h:\n", ".sh"))

    def test_flags_printenv(self):
        self.assertEqual(1, _run("printenv > env.txt\n", ".sh"))

    def test_flags_set_x(self):
        self.assertEqual(1, _run("set -x\n", ".sh"))

    def test_ignores_mkdir_p(self):
        self.assertEqual(0, _run("mkdir -p $DEPLOY_BASE/repos\n", ".sh"))

    def test_ignores_set_a_allexport(self):
        # set -a (allexport) for sourcing an env file is NOT xtrace.
        self.assertEqual(0, _run("set -a && . /etc/claude-bot/claude-bot.env && set +a\n", ".sh"))

    def test_ignores_commented_leak(self):
        self.assertEqual(0, _run("# example: gh auth login --token $X\n", ".sh"))

    def test_ignores_token_usage_report(self):
        # $TOKENS_TODAY is a count, not a credential (counter suffix).
        self.assertEqual(0, _run('echo "today=${TOKENS_TODAY}"\n', ".sh"))


# ---------------------------------------------------------------------------
# Whole-repo gate (the real CI assertion)
# ---------------------------------------------------------------------------

class TestRepoIsClean(unittest.TestCase):
    def test_repository_sources_have_no_secret_args(self):
        """The scanner must pass on the real codebase it gates in CI."""
        rc = scan.main([])  # default globs → repo-root sources
        self.assertEqual(0, rc, "secret-arg scan found a violation in the repo")


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""
Tests for the post-deploy smoke canary (issue #241, mechanism M1).

These are the acceptance tests named in issue #241:

  * TestSmokeCatchesBrokenImport  — a deployed file with a syntax error → the
    canary fails (so self-update rolls back).
  * TestSmokeCatchesLayer1Regression — a missing `timedelta` import in the
    patrol dedup path (the original "5 duplicate issues" incident) → the canary
    fails. This is the silent fail-open class: the NameError is swallowed by a
    broad `except Exception`, so the only way to catch it at deploy time is to
    prove the dedup path actually reaches its `gh()` call.
  * TestSmokeAllowsCleanDeploy    — a normal, healthy tree → the canary passes.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
# Make the repo root importable so `import smoke` / `import patrol` resolve.
sys.path.insert(0, str(REPO_ROOT))

# bin/ is not a package; load bin/smoke.py as a module by file path.
import importlib.util  # noqa: E402

_SMOKE_PATH = REPO_ROOT / "bin" / "smoke.py"
_spec = importlib.util.spec_from_file_location("smoke_canary", _SMOKE_PATH)
smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke)


class _ModuleStateSnapshot(unittest.TestCase):
    """Base: snapshot/restore sys.modules + sys.path so canary imports that
    mutate module state cannot leak between tests or corrupt the test runner."""

    def setUp(self):
        self._path_save = list(sys.path)
        self._modules_save = {
            name: sys.modules[name]
            for name in smoke.TOP_LEVEL_MODULES
            if name in sys.modules
        }

    def tearDown(self):
        sys.path[:] = self._path_save
        for name in smoke.TOP_LEVEL_MODULES:
            if name in self._modules_save:
                sys.modules[name] = self._modules_save[name]
            else:
                sys.modules.pop(name, None)


class TestSmokeCatchesBrokenImport(_ModuleStateSnapshot):
    """A deployed module that cannot be imported (syntax error / broken import)
    must fail the canary — this is what triggers a roll-back in self-update."""

    def test_syntax_error_fails_canary(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A broken patrol.py at the front of sys.path shadows the real one.
            with open(os.path.join(tmp, "patrol.py"), "w") as f:
                f.write("def broken(:\n    this is not valid python\n")
            sys.path.insert(0, tmp)
            # Drop any cached patrol so the broken one is imported fresh.
            sys.modules.pop("patrol", None)

            with self.assertRaises(smoke.SmokeFail) as ctx:
                smoke.check_import_every_module(Path(tmp))

            self.assertIn("patrol", str(ctx.exception))


class TestSmokeCatchesLayer1Regression(_ModuleStateSnapshot):
    """The original incident: `timedelta` used by the dedup path but missing
    from the `from datetime import ...` line. The resulting NameError is
    swallowed by a broad `except Exception`, so dedup silently stops working.
    The canary must surface this by proving the dedup path never reaches gh()."""

    def test_missing_timedelta_fails_canary(self):
        import patrol

        self.assertTrue(hasattr(patrol, "timedelta"), "test setup: patrol has timedelta")
        saved = patrol.timedelta
        try:
            # Reproduce the regression exactly: the name is gone from the module
            # namespace, exactly as if the import line omitted it.
            del patrol.timedelta
            with self.assertRaises(smoke.SmokeFail) as ctx:
                smoke.check_layer1_dedup_path_runs(REPO_ROOT)
            msg = str(ctx.exception)
            # The failure must point at the swallowed-import root cause, not a
            # misleading "wrong return value" message.
            self.assertIn("never reached the gh()", msg)
        finally:
            patrol.timedelta = saved

    def test_healthy_dedup_path_passes(self):
        # Sanity check: with the real imports intact, the canary passes and the
        # gh() call is genuinely reached.
        import patrol
        self.assertTrue(hasattr(patrol, "timedelta"))
        # No assertion needed — it returns None on success.
        smoke.check_layer1_dedup_path_runs(REPO_ROOT)


class TestSmokeAllowsCleanDeploy(unittest.TestCase):
    """A normal, healthy deployed tree must pass the full canary end-to-end."""

    def test_clean_tree_passes(self):
        env = dict(os.environ)
        # No DB in CI → provider-state check skips (never a false positive).
        env.pop("DB_PATH", None)
        env.pop("SMOKE_DB_PATH", None)
        env["PYTHONPATH"] = str(REPO_ROOT)
        result = subprocess.run(
            [sys.executable, str(_SMOKE_PATH),
             "--deploy-dir", str(REPO_ROOT), "--timeout", "60"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(
            0, result.returncode,
            f"clean tree should pass the canary.\nstdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}",
        )
        self.assertIn("PASS", result.stdout)

    def test_bad_deploy_dir_returns_operational_error(self):
        # A non-existent deploy dir is an operational error (exit 2), not a
        # canary check failure — and must never pass silently.
        result = subprocess.run(
            [sys.executable, str(_SMOKE_PATH),
             "--deploy-dir", "/does/not/exist", "--timeout", "5"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(0, result.returncode)


if __name__ == "__main__":
    unittest.main(verbosity=2)

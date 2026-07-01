#!/usr/bin/env python3
"""
Post-deploy smoke canary (issue #241, mechanism M1).

A bounded, side-effect-free canary run by `bin/self-update.sh` immediately after
a deploy verifies services are active. It catches *behavioral* regressions that
`py_compile` and unit tests cannot — because those never execute the deployed
code in the production environment.

What it verifies (every check must be ZERO false positives, since a failure
rolls the deploy back):

  1. IMPORT EVERY DEPLOYED TOP-LEVEL MODULE
     A syntax error, a broken `import`, or a module-level `NameError` in any
     production module fails here. (Catches the "broken import" class.)

  2. THE PATROL LAYER-1 DEDUP PATH ACTUALLY RUNS
     `patrol.signature_already_addressed_upstream` is the dedup that prevents
     duplicate issues. Its helpers compute a lookback window with `timedelta`
     *before* calling `gh()`, and that arithmetic is wrapped in a broad
     `except Exception: return []` that silently swallows a missing-import
     `NameError` (issue #241 pattern 2 — the original "5 duplicate issues"
     incident). We monkeypatch `patrol.gh` with a recorder and assert the call
     is *reached*: if any name used before it (e.g. `timedelta`) is undefined,
     the `NameError` is swallowed, `gh` is never called, and the smoke fails —
     surfacing the bug in seconds rather than after 5 duplicate issues.

  3. PROVIDER STATE IS QUERYABLE (when a DB is available)
     The worker's claim path depends on `provider_account_state`. We run a
     read-only SELECT and assert a row exists. Skipped gracefully when no DB is
     configured (e.g. running standalone in CI), so it can never produce a
     false positive.

Exit codes: 0 = pass, 1 = a canary check failed, 2 = operational error
(timeout / bad arguments). Any non-zero exit triggers a roll-back in
`bin/self-update.sh`.
"""
from __future__ import annotations

import argparse
import importlib
import os
import signal
import sqlite3
import sys
import time
import traceback
from pathlib import Path


class SmokeFail(Exception):
    """A canary check failed — the deployed code is behaviorally broken."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Modules the bot actually runs in production. We import an explicit, curated
# list rather than blindly importing every *.py at the deploy root: that keeps
# the canary deterministic and avoids importing one-off scripts / scratch files
# that happen to live at the root (which would cause false-positive rollbacks).
TOP_LEVEL_MODULES = [
    "bot_lease",
    "claude_ops",
    "db",
    "feishu_bot",
    "git_ops",
    "model_registry",
    "notify",
    "patrol",
    "provider",
    "scheduler",
    "self_edit",
    "status_server",
    "watchdog",
    "webhook_server",
    "worker",
]


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def check_import_every_module(deploy_dir: Path) -> None:
    """Import every production module from the deployed tree.

    A SyntaxError, ImportError, or module-level NameError in any deployed
    module fails the canary. This is the single highest-value check: it would
    have caught tonight's "broken import" class within seconds of deploy.
    """
    failures: list[str] = []
    for name in TOP_LEVEL_MODULES:
        # Force a fresh import from the deployed tree (not a stale cached one).
        sys.modules.pop(name, None)
        try:
            importlib.import_module(name)
        except BaseException as exc:  # noqa: BLE001 — we WANT every failure.
            failures.append(f"  import {name}: {type(exc).__name__}: {exc}")
    if failures:
        raise SmokeFail(
            "import check failed — one or more deployed modules are broken:\n"
            + "\n".join(failures)
        )


def check_layer1_dedup_path_runs(deploy_dir: Path) -> None:
    """Exercise patrol's signature dedup and prove it reaches the `gh()` call.

    The dedup helpers compute a date window with `timedelta` *before* calling
    `gh()`, all inside a broad ``except Exception: return []``. If a name used
    in that arithmetic (historically ``timedelta``) is not imported, the
    resulting ``NameError`` is silently swallowed and dedup quietly stops
    deduping — exactly the silent fail-open that produced 5 duplicate issues
    (issue #241 pattern 2).

    We replace ``patrol.gh`` with a recorder returning valid empty JSON and
    assert it is actually invoked. If the pre-`gh` arithmetic raises and is
    swallowed, ``gh`` is never reached → canary fails.
    """
    import patrol  # imported fresh by check_import_every_module

    calls = {"n": 0}
    real_gh = getattr(patrol, "gh", None)

    def fake_gh(args, *a, **kw):
        calls["n"] += 1
        # Valid empty JSON list for any `gh issue list --json ...` call so the
        # helper parses successfully and returns []. Crucially we do NOT
        # short-circuit: the date arithmetic runs before this returns.
        return "[]"

    patrol.gh = fake_gh
    try:
        result = patrol.signature_already_addressed_upstream(
            "test/repo", "known-signature-that-must-match", "some title",
        )
    finally:
        if real_gh is not None:
            patrol.gh = real_gh
        else:
            try:
                del patrol.gh
            except AttributeError:
                pass

    if result is not None:
        raise SmokeFail(
            f"layer1: signature_already_addressed_upstream should return None "
            f"for a test repo with no closed issues, got {result!r}"
        )
    if calls["n"] < 1:
        raise SmokeFail(
            "layer1: patrol.signature_already_addressed_upstream never reached "
            "the gh() call. A name used earlier in the dedup path (e.g. a "
            "missing `timedelta` import) most likely raised inside patrol's "
            "broad `except Exception` and was silently swallowed — the exact "
            "silent fail-open that caused 5 duplicate issues (issue #241 "
            "pattern 2). Check the imports in patrol.py."
        )


def check_provider_state_queryable(deploy_dir: Path) -> None:
    """Read-only check that provider_account_state is queryable and non-empty.

    The worker's claim path depends on this table. We run only a SELECT — never
    a write — so this is side-effect-free even against the live production DB.
    Gracefully skipped when no DB is configured (standalone CI runs), so it can
    never cause a false-positive roll-back.
    """
    db_path = os.environ.get("SMOKE_DB_PATH") or os.environ.get("DB_PATH")
    if not db_path or not os.path.isfile(db_path):
        print("smoke: provider-state check skipped (no DB configured)")
        return
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM provider_account_state"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise SmokeFail(
            f"provider-state: cannot query provider_account_state on {db_path}: "
            f"{exc}"
        )
    count = row[0] if row else 0
    if count < 1:
        raise SmokeFail(
            f"provider-state: provider_account_state has no rows in {db_path} "
            f"— the worker claim path would see no provider and stay idle"
        )


CHECKS = [
    ("import every deployed module", check_import_every_module),
    ("patrol layer-1 dedup path runs", check_layer1_dedup_path_runs),
    ("provider state queryable", check_provider_state_queryable),
]


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def _format_timeout_handler(signum, frame):  # noqa: ARG001
    raise SmokeFail("smoke canary exceeded its time budget (timeout)")


def run(deploy_dir: Path, timeout: int) -> int:
    # Import the DEPLOYED modules, not the dev checkout that launched us.
    deploy_str = str(deploy_dir)
    if deploy_str not in sys.path:
        sys.path.insert(0, deploy_str)

    started = time.time()
    print(f"smoke: post-deploy canary against {deploy_dir} (timeout={timeout}s)")

    ran = 0
    for label, fn in CHECKS:
        ran += 1
        print(f"smoke: [{ran}/{len(CHECKS)}] {label} ...", flush=True)
        fn(deploy_dir)
        print(f"smoke: [{ran}/{len(CHECKS)}] {label} OK")

    elapsed = time.time() - started
    print(f"smoke: PASS ({elapsed:.1f}s) — deployed code is behaviorally healthy")
    return 0


def main(argv: list[str] | None = None) -> int:
    default_deploy = str(Path(__file__).resolve().parent.parent)
    parser = argparse.ArgumentParser(description="Post-deploy smoke canary (issue #241).")
    parser.add_argument(
        "--deploy-dir",
        default=os.environ.get("SMOKE_DEPLOY_DIR", default_deploy),
        help="directory of deployed code to canary (default: parent of this script's bin/)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=int(os.environ.get("SMOKE_TIMEOUT", "60")),
        help="hard time budget in seconds (default: 60)",
    )
    args = parser.parse_args(argv)

    deploy_dir = Path(args.deploy_dir).resolve()
    if not deploy_dir.is_dir():
        print(f"smoke: ERROR deploy-dir does not exist: {deploy_dir}", file=sys.stderr)
        return 2

    # Bound the whole canary with SIGALRM. self-update.sh also wraps the call
    # in `timeout`, but this internal guard makes the script safe standalone.
    try:
        signal.signal(signal.SIGALRM, _format_timeout_handler)
    except (ValueError, OSError):
        # Not supported on this platform / not main thread — rely on the outer
        # `timeout` wrapper instead.
        pass
    else:
        signal.alarm(max(1, args.timeout))

    try:
        return run(deploy_dir, args.timeout)
    except SmokeFail as exc:
        print(f"smoke: FAIL — {exc}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 1
    except BaseException as exc:  # noqa: BLE001 — operational error, never silent.
        print(f"smoke: ERROR — {type(exc).__name__}: {exc}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 2
    finally:
        try:
            signal.alarm(0)
        except (ValueError, OSError):
            pass


if __name__ == "__main__":
    sys.exit(main())

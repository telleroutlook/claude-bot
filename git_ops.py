#!/usr/bin/env python3
"""
Git and GitHub operations — worktree management, gh CLI wrappers, PR lifecycle.
"""

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path

log = logging.getLogger("git_ops")

# ---------------------------------------------------------------------------
# Optional notification integration
# ---------------------------------------------------------------------------

try:
    from notify import notify_merged, notify_failed, notify_circuit_breaker, notify_rate_limited
except ImportError:
    def notify_merged(*a, **k): pass
    def notify_failed(*a, **k): pass
    def notify_circuit_breaker(*a, **k): pass
    def notify_rate_limited(*a, **k): pass

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CLAUDE_OVERLAY_PATH = os.environ.get("CLAUDE_OVERLAY_PATH", "/srv/claude-bot/claude-overlay")
GH_TOKEN = os.environ.get("GH_TOKEN", "")
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")

CMD_TO_PATTERNS = {
    "bun test": ["Bash(bun test)", "Bash(bun test *)"],
    "bun run build": ["Bash(bun run build)", "Bash(bun run build *)"],
    "bun run lint": ["Bash(bun run lint)", "Bash(bun run lint *)"],
    "bun run typecheck": ["Bash(bun run typecheck)", "Bash(bun run typecheck *)"],
    "pnpm test": ["Bash(pnpm test)", "Bash(pnpm test *)"],
    "pnpm run build": ["Bash(pnpm run build)", "Bash(pnpm run build *)"],
    "pnpm run lint": ["Bash(pnpm run lint)", "Bash(pnpm run lint *)"],
    "npm test": ["Bash(npm test)", "Bash(npm test *)"],
    "npm run build": ["Bash(npm run build)", "Bash(npm run build *)"],
    "npm run lint": ["Bash(npm run lint)", "Bash(npm run lint *)"],
    "npm run typecheck": ["Bash(npm run typecheck)", "Bash(npm run typecheck *)"],
    "npm run check:all": ["Bash(npm run check:all)"],
    "npm run verify:all": ["Bash(npm run verify:all)"],
}


# ---------------------------------------------------------------------------
# Core git / gh helpers
# ---------------------------------------------------------------------------

def git(args: list[str], cwd: str | None = None, git_dir: str | None = None,
        capture: bool = True, check: bool = True) -> str:
    cmd = ["git"]
    if git_dir:
        cmd += ["--git-dir", git_dir]
    cmd += args
    result = subprocess.run(cmd, capture_output=capture, text=True, cwd=cwd, timeout=120)
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def gh(args: list[str], capture: bool = True, check: bool = True) -> str | None:
    env = os.environ.copy()
    if GH_TOKEN:
        env["GH_TOKEN"] = GH_TOKEN
    result = subprocess.run(
        ["gh"] + args,
        capture_output=capture,
        text=True,
        timeout=60,
        env=env,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {(result.stderr or '').strip()}")
    return result.stdout.strip() if capture else None


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")[:40]


# ---------------------------------------------------------------------------
# Worktree helpers
# ---------------------------------------------------------------------------

def inject_claude_agents(worktree_path: str):
    """Copy .claude/agents/ overlay into worktree if the repo doesn't already have them."""
    overlay = Path(CLAUDE_OVERLAY_PATH)
    if not overlay.exists():
        return
    dst_claude = Path(worktree_path) / ".claude"
    dst_claude.mkdir(exist_ok=True)
    dst_agents = dst_claude / "agents"
    dst_agents.mkdir(exist_ok=True)
    for src in (overlay / "agents").glob("*.md"):
        dst = dst_agents / src.name
        if not dst.exists():
            import shutil
            shutil.copy2(src, dst)
            log.debug("Injected agent: %s", src.name)


def _preinstall_deps(worktree_path: str):
    """Pre-install dependencies so Claude doesn't need to do it."""
    path = Path(worktree_path)
    import subprocess as _sp

    # Detect package manager and install
    if (path / "bun.lock").exists() or (path / "bun.lockb").exists():
        result = _sp.run(["bun", "install", "--frozen-lockfile"],
                        cwd=worktree_path, capture_output=True, timeout=120)
        if result.returncode == 0:
            log.info("Pre-installed deps with bun in %s", worktree_path)
        else:
            log.info("preinstall: bun failed (non-fatal, Claude will handle): %s", result.stderr.decode()[:200])
    elif (path / "package-lock.json").exists():
        result = _sp.run(["npm", "ci", "--prefer-offline"],
                        cwd=worktree_path, capture_output=True, timeout=120)
        if result.returncode == 0:
            log.info("Pre-installed deps with npm ci in %s", worktree_path)
        else:
            log.info("preinstall: npm ci failed (non-fatal, Claude will handle): %s", result.stderr.decode()[:200])
    elif (path / "requirements.txt").exists():
        result = _sp.run(["pip", "install", "-r", "requirements.txt", "-q"],
                        cwd=worktree_path, capture_output=True, timeout=120)
        if result.returncode == 0:
            log.info("Pre-installed Python deps in %s", worktree_path)


def create_worktree(bare_repo_path: str, worktree_path: str,
                    branch: str, base_branch: str):
    log.info("Creating worktree at %s (branch %s)", worktree_path, branch)
    # Fetch into the bare repo — updates refs/heads/<branch> directly (no origin/ prefix in bare repos)
    git(["fetch", "origin", f"{base_branch}:{base_branch}", "--force", "--prune"],
        git_dir=bare_repo_path, check=False)
    # Fall back to plain fetch if refspec fails (e.g. first-time with no local ref yet)
    git(["fetch", "origin"], git_dir=bare_repo_path, check=False)

    # Delete stale local branch if it exists (from a previous failed attempt)
    git(["branch", "-D", branch], git_dir=bare_repo_path, check=False)

    Path(worktree_path).parent.mkdir(parents=True, exist_ok=True)
    # In a bare repo, refs are refs/heads/<base_branch>, not refs/remotes/origin/<base_branch>
    git(
        ["worktree", "add", "-B", branch, worktree_path, base_branch],
        git_dir=bare_repo_path,
    )
    inject_claude_agents(worktree_path)
    _preinstall_deps(worktree_path)


def recover_worktree(worktree_path: str, branch: str, base_branch: str):
    log.info("Recovering worktree at %s", worktree_path)
    git(["fetch", "origin"], cwd=worktree_path, check=False)
    remote_exists = subprocess.run(
        ["git", "ls-remote", "--exit-code", "--heads", "origin", branch],
        capture_output=True,
        cwd=worktree_path,
    ).returncode == 0

    if remote_exists:
        git(["checkout", branch], cwd=worktree_path, check=False)
        # Use check=False — if remote ref is ambiguous/missing, fall back gracefully
        result = subprocess.run(
            ["git", "reset", "--hard", f"origin/{branch}"],
            capture_output=True, text=True, cwd=worktree_path,
        )
        if result.returncode != 0:
            log.warning("recover_worktree: reset --hard failed (%s) — falling back to base branch",
                        result.stderr.strip()[:200])
            # Fall back: reset to base branch HEAD so job can retry cleanly
            git(["fetch", "origin", base_branch], cwd=worktree_path, check=False)
            git(["reset", "--hard", f"origin/{base_branch}"], cwd=worktree_path, check=False)
            log.info("Fell back to origin/%s — job will re-implement from scratch", base_branch)
    else:
        # Branch exists locally but not yet pushed — just ensure we're on it
        git(["checkout", branch], cwd=worktree_path, check=False)


def remove_worktree(worktree_path: str, bare_repo_path: str):
    if Path(worktree_path).exists():
        git(["worktree", "remove", "--force", worktree_path], git_dir=bare_repo_path, check=False)
        git(["worktree", "prune"], git_dir=bare_repo_path, check=False)


# ---------------------------------------------------------------------------
# settings.local.json generation
# ---------------------------------------------------------------------------

def write_claude_local_permissions(worktree_path: str, test_cmds: list[str]):
    allow: list[str] = []
    for cmd in test_cmds:
        patterns = CMD_TO_PATTERNS.get(cmd.strip())
        if patterns:
            allow.extend(patterns)
        else:
            log.warning("Unknown test_cmd pattern: %r — skipping local allowlist entry", cmd)
    data = {"permissions": {"allow": sorted(set(allow))}}
    claude_dir = Path(worktree_path) / ".claude"
    claude_dir.mkdir(exist_ok=True)
    with open(claude_dir / "settings.local.json", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    log.debug("Wrote .claude/settings.local.json with %d allow rules", len(allow))


# ---------------------------------------------------------------------------
# GitHub operations
# ---------------------------------------------------------------------------

def is_issue_still_open(repo: str, issue_number: int) -> bool:
    """Return True if the issue is still open (or if we can't determine). Fails open."""
    out = gh(["issue", "view", str(issue_number), "--repo", repo,
              "--json", "state", "--jq", ".state"], check=False)
    if out and out.strip().upper() == "CLOSED":
        return False
    return True  # fail open


def branch_has_commits_ahead(worktree_path: str, base_branch: str) -> bool:
    """Return True if HEAD on the current branch has commits ahead of origin/<base_branch>.

    This detects the case where a previous WIP checkpoint already committed changes
    to the branch, so the implementer step can be safely skipped on retry.
    """
    # Ensure we have a fresh view of origin
    subprocess.run(["git", "fetch", "origin", base_branch], capture_output=True,
                   text=True, cwd=worktree_path, timeout=30)
    result = subprocess.run(
        ["git", "rev-list", "--count", f"HEAD...origin/{base_branch}", "--right-only"],
        capture_output=True, text=True, cwd=worktree_path, timeout=30,
    )
    if result.returncode != 0:
        return False
    try:
        return int(result.stdout.strip()) > 0
    except (ValueError, TypeError):
        return False


def amend_wip_and_push(worktree_path: str, title: str, issue_number: int,
                        branch: str, base_branch: str = "main"):
    """Amend the existing WIP commit with a proper message and push.

    Used when the branch already has commits from a previous WIP checkpoint,
    so there's nothing new to stage but we still need a clean commit message.
    """
    git(["commit", "--amend", "-m",
         f"fix: {title} (#{issue_number})\n\nCloses #{issue_number}"],
        cwd=worktree_path)

    if DRY_RUN:
        log.info("[DRY_RUN] Would push branch %s — skipping", branch)
        return

    result = subprocess.run(
        ["git", "push", "-u", "origin", branch, "--force"],
        capture_output=True, text=True, cwd=worktree_path, timeout=60,
    )
    if result.returncode != 0:
        log.warning("Push failed, attempting rebase: %s", result.stderr.strip()[:200])
        git(["fetch", "origin"], cwd=worktree_path, check=False)
        rebase_result = subprocess.run(
            ["git", "rebase", f"origin/{base_branch}"],
            capture_output=True, text=True, cwd=worktree_path, timeout=60,
        )
        if rebase_result.returncode != 0:
            git(["rebase", "--abort"], cwd=worktree_path, check=False)
            raise RuntimeError(
                f"Rebase conflict on {branch} against origin/{base_branch}. "
                f"Rebase output: {rebase_result.stderr.strip()[:300]}"
            )
        git(["push", "-u", "origin", branch, "--force"], cwd=worktree_path)
    log.info("Pushed branch %s (amended WIP commit)", branch)


def commit_and_push(worktree_path: str, title: str, issue_number: int, branch: str, base_branch: str = "main") -> bool:
    """Stage all changes, commit, and push. Returns False when nothing was staged."""
    git(["add", "-A"], cwd=worktree_path)
    diff = git(["diff", "--cached", "--stat"], cwd=worktree_path)
    if not diff.strip():
        log.warning("No changes staged in %s — skipping commit", worktree_path)
        return False
    git(["commit", "-m", f"fix: {title} (#{issue_number})\n\nCloses #{issue_number}"], cwd=worktree_path)

    if DRY_RUN:
        log.info("[DRY_RUN] Would push branch %s — skipping", branch)
        return True

    result = subprocess.run(
        ["git", "push", "-u", "origin", branch, "--force"],
        capture_output=True, text=True, cwd=worktree_path, timeout=60,
    )
    if result.returncode != 0:
        log.warning("Push failed, attempting rebase: %s", result.stderr.strip()[:200])
        git(["fetch", "origin"], cwd=worktree_path, check=False)
        rebase_result = subprocess.run(
            ["git", "rebase", f"origin/{base_branch}"],
            capture_output=True, text=True, cwd=worktree_path, timeout=60,
        )
        if rebase_result.returncode != 0:
            # Rebase conflict — abort and raise for caller to handle
            git(["rebase", "--abort"], cwd=worktree_path, check=False)
            raise RuntimeError(
                f"Rebase conflict on {branch} against origin/{base_branch}. "
                f"Rebase output: {rebase_result.stderr.strip()[:300]}"
            )
        git(["push", "-u", "origin", branch, "--force"], cwd=worktree_path)
    log.info("Pushed branch %s", branch)
    return True


def wip_checkpoint(worktree_path: str, issue_number: int):
    git(["add", "-A"], cwd=worktree_path)
    diff = git(["diff", "--cached", "--stat"], cwd=worktree_path, check=False)
    if diff.strip():
        git(["commit", "-m", f"wip: claude progress for issue #{issue_number}",
             "--no-verify"], cwd=worktree_path, check=False)
        log.info("WIP checkpoint created for issue #%d", issue_number)


def create_or_update_pr(repo: str, base_branch: str, branch: str,
                         title: str, issue_number: int, test_cmd: str,
                         tokens: int = 0, retries: int = 0) -> str:
    # Check if PR already exists
    existing = gh([
        "pr", "list", "--repo", repo, "--head", branch,
        "--json", "number", "--limit", "1",
    ], check=False)
    if existing:
        try:
            prs = json.loads(existing)
            if prs:
                pr_number = prs[0]["number"]
                log.info("PR #%d already exists, updating", pr_number)
                return str(pr_number)
        except (json.JSONDecodeError, KeyError):
            pass

    stats_line = ""
    if tokens > 0:
        stats_line = f"\n> 📊 tokens: {tokens:,} | retries: {retries}\n"

    body = (
        f"Closes #{issue_number}\n\n"
        f"{stats_line}"
        f"Generated by Claude Code GLM autonomous worker.\n\n"
        f"Local verification:\n"
        f"```\n{test_cmd}\n```\n\n"
        f"Safety:\n"
        f"- GitHub operations executed by outer worker.\n"
        f"- Claude subagent did not receive GitHub token.\n"
        f"- AI review required before merge."
    )
    out = gh([
        "pr", "create",
        "--repo", repo,
        "--base", base_branch,
        "--head", branch,
        "--title", f"fix: {title} (#{issue_number})",
        "--body", body,
    ])
    # Extract PR number from URL
    m = re.search(r"/pull/(\d+)", out or "")
    if not m:
        raise RuntimeError(f"Could not parse PR number from: {out}")
    pr_number = m.group(1)
    log.info("Created PR #%s", pr_number)
    return pr_number


def get_pr_head_sha(repo: str, pr_number: str) -> str:
    return gh(["pr", "view", pr_number, "--repo", repo, "--json", "headRefOid", "-q", ".headRefOid"])


def wait_for_ci(repo: str, pr_number: str, timeout_s: int = 1200) -> bool:
    log.info("Waiting for required CI checks on PR #%s (timeout=%ds)", pr_number, timeout_s)
    env = os.environ.copy()
    if GH_TOKEN:
        env["GH_TOKEN"] = GH_TOKEN
    try:
        result = subprocess.run(
            ["gh", "pr", "checks", pr_number, "--repo", repo, "--required", "--watch", "--fail-fast"],
            capture_output=True, text=True, timeout=timeout_s, env=env,
        )
        stdout = (result.stdout or "") + (result.stderr or "")
        if "no required checks" in stdout.lower() or "no checks" in stdout.lower():
            # Even with no required checks, fail if there are explicit failures
            check_result = subprocess.run(
                ["gh", "pr", "checks", pr_number, "--repo", repo, "--json", "name,conclusion"],
                capture_output=True, text=True, timeout=30, env=env,
            )
            if check_result.returncode == 0 and check_result.stdout.strip():
                try:
                    checks = json.loads(check_result.stdout)
                    failed = [c for c in checks if c.get("conclusion") == "FAILURE"]
                    if failed:
                        log.warning("PR has %d failed CI checks: %s", len(failed), [c["name"] for c in failed])
                        return False
                except Exception:
                    pass
            log.info("No required CI checks configured — treating as passed")
            return True
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        log.warning("CI wait timed out after %ds — treating as failed", timeout_s)
        return False
    except Exception as e:
        log.warning("CI wait error: %s — treating as passed", e)
        return True


def get_failed_ci_logs(repo: str, branch: str) -> str:
    runs = gh([
        "run", "list", "--repo", repo,
        "--branch", branch,
        "--json", "databaseId,status,conclusion",
        "--limit", "5",
    ], check=False)
    if not runs:
        return ""
    try:
        run_list = json.loads(runs)
    except json.JSONDecodeError:
        return ""

    logs: list[str] = []
    for run in run_list:
        if run.get("conclusion") == "failure":
            run_id = run["databaseId"]
            log_out = gh(["run", "view", str(run_id), "--repo", repo, "--log-failed"], check=False)
            if log_out:
                logs.append(log_out)
    return "\n".join(logs)


def post_ai_review_status(repo: str, head_sha: str, state: str, pr_url: str):
    description = "AI reviewer approved" if state == "success" else "AI reviewer found blocking issues"
    gh([
        "api",
        "--method", "POST",
        "-H", "Accept: application/vnd.github+json",
        f"/repos/{repo}/statuses/{head_sha}",
        "-f", f"state={state}",
        "-f", "context=ai-review",
        "-f", f"description={description}",
        "-f", f"target_url={pr_url}",
    ])
    log.info("Posted ai-review status=%s for %s", state, head_sha)


def merge_pr(repo: str, pr_number: str, head_sha: str):
    if DRY_RUN:
        log.info("[DRY_RUN] Would merge PR #%s in %s — skipping", pr_number, repo)
        return
    current_sha = get_pr_head_sha(repo, pr_number).lower()
    sha_norm = head_sha.lower()
    if sha_norm != current_sha:
        raise RuntimeError(
            f"SHA mismatch: reviewed {sha_norm[:12]} but current is {current_sha[:12]}"
        )
    gh([
        "pr", "merge", pr_number,
        "--repo", repo,
        "--squash",
        "--auto",
        "--delete-branch",
        "--match-head-commit", head_sha,
    ])
    log.info("Merged PR #%s", pr_number)


def verify_main_after_merge(repo: str, base_branch: str, test_cmds: list[str],
                             bare_repo_path: str, pr_number: str) -> tuple[bool, str]:
    """Pull main and run tests. If they fail, revert the PR.

    Returns:
        (ok, failure_output) — ok is True when main is healthy.
        When ok is False, failure_output contains the test failure output
        so the caller can re-queue the job with that context.
    """
    from claude_ops import run_local_tests
    tmp_path = f"/tmp/verify-main-{repo.replace('/', '_')}-{int(time.time())}"
    try:
        # Create a temp worktree on main
        git(["fetch", "origin", f"{base_branch}:{base_branch}", "--force"],
            git_dir=bare_repo_path, check=False)
        git(["fetch", "origin"], git_dir=bare_repo_path, check=False)
        Path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
        git(["worktree", "add", tmp_path, base_branch], git_dir=bare_repo_path)

        if not test_cmds:
            return True, ""

        ok, output = run_local_tests(test_cmds, tmp_path)
        if not ok:
            log.error("Main branch health check FAILED after merge of PR #%s:\n%s",
                      pr_number, output[:2000])
            # Auto-revert
            try:
                gh(["pr", "revert", pr_number, "--repo", repo,
                    "--title", f"revert: PR #{pr_number} broke main",
                    "--body", f"Automatically reverted because post-merge tests failed.\n\n```\n{output[:1000]}\n```"],
                   check=False)
                log.warning("Auto-reverted PR #%s", pr_number)
            except Exception as e:
                log.error("Could not auto-revert: %s", e)
            return False, output[:2000]
        log.info("Main branch health check passed after merging PR #%s", pr_number)
        return True, ""
    except Exception as e:
        log.warning("Main branch health check error: %s", e)
        return True, ""  # fail open — don't revert on infrastructure errors
    finally:
        try:
            git(["worktree", "remove", "--force", tmp_path],
                git_dir=bare_repo_path, check=False)
        except Exception:
            pass

#!/usr/bin/env python3
"""
Claude Code invocation, local test runner, AI review, failure diagnosis.
"""

import json
import logging
import os
import re
import shlex
import sqlite3
import subprocess
import time
import tempfile
from pathlib import Path

log = logging.getLogger("claude_ops")

# Per-worktree empty-diff streak for run_claude — see claude-bot-go#23.
# Reset when the agent produces a change; a rising counter means the agent
# is being invoked but not touching the worktree (rate limits, sandbox issues,
# short prompts). We only *observe*; downstream (empty_diff judgement) still
# owns the block/retry decision.
RUN_CLAUDE_EMPTY_DIFF_COUNT: dict = {}

# Stores token usage from the most recent _call_reviewer_api call.
# Read by worker.py after run_ai_review returns.
_last_reviewer_tokens: tuple[int, int] = (0, 0)

from git_ops import git, gh
from model_registry import DEFAULT_AI_MODEL, REVIEW_MODEL

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

JOB_HARD_TIMEOUT_SECS = int(os.environ.get("JOB_HARD_TIMEOUT_SECS", "2700"))  # 45 min
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
MCP_CONFIG_PATH = os.environ.get("MCP_CONFIG_PATH", "/srv/claude-bot/empty-mcp.json")


# ---------------------------------------------------------------------------
# Worktree DB isolation (issue #162)
# ---------------------------------------------------------------------------

def isolated_db_path_for_worktree(worktree_path: str) -> str:
    wt_name = Path(worktree_path).name or "worktree"
    fd, path = tempfile.mkstemp(suffix=".sqlite3", prefix=f"worktree_{wt_name}_db_")
    os.close(fd)
    return path


def cleanup_isolated_db(path) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        log.debug("could not remove isolated worktree DB %s: %s", path, e)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def log_section(title: str):
    log.info("─" * 60)
    log.info("  %s", title)
    log.info("─" * 60)


def effort_for_job(model_tier: str, review_tier: str | None = None) -> str:
    if model_tier == "hard" or review_tier == "deep":
        return "max"
    return "high"


# ---------------------------------------------------------------------------
# Claude Code invocation
# ---------------------------------------------------------------------------

def run_claude(
    prompt: str,
    worktree_path: str,
    model_alias: str,
    effort: str,
    agent: str,
    max_turns: int,
    repo_cfg: dict,
    job: sqlite3.Row,
    enable_ultracode: bool = False,
    timeout_secs: int = 2700,
    provider: str = "zai-glm",
) -> tuple[bool, str, int, int]:
    """Run the selected coding agent and return (success, output_text, token_input, token_output)."""

    GH_TOKEN = os.environ.get("GH_TOKEN", "")

    env = os.environ.copy()
    # Strip secrets from Claude subprocess — it must not hold GitHub or npm tokens
    for secret_key in ("GH_TOKEN", "GITHUB_TOKEN", "NPM_TOKEN", "ANTHROPIC_API_KEY"):
        env.pop(secret_key, None)

    env.update({
        "PROJECT_NAME": repo_cfg["project_name"],
        "BARE_REPO_PATH": repo_cfg["bare_repo_path"],
        "BASE_BRANCH": repo_cfg.get("base_branch", "main"),
        "WORKTREE_ROOT": repo_cfg["worktree_root"],
        "CLAUDE_CODE_EFFORT_LEVEL": effort,
    })

    # Disable workflow by default; only unset for ultracode jobs
    if enable_ultracode:
        env.pop("CLAUDE_CODE_DISABLE_WORKFLOWS", None)
    else:
        env["CLAUDE_CODE_DISABLE_WORKFLOWS"] = "1"

    if provider == "codex":
        model_tier = job["model_tier"] if "model_tier" in job.keys() else "normal"
        if model_tier == "docs":
            codex_model = os.environ.get("FALLBACK_CODEX_DOCS_MODEL", "gpt-5.4-mini")
        else:
            codex_model = os.environ.get("FALLBACK_CODEX_NORMAL_MODEL", "gpt-5.5")
        cmd = [
            "codex", "exec",
            "--model", codex_model,
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            prompt,
        ]
        log.info("Running codex: model=%s tier=%s timeout=%ds", codex_model, model_tier, timeout_secs)
    else:
        cmd = [
            "claude", "-p", prompt,
            "--agent", agent,
            "--model", model_alias,
            "--effort", effort,
            "--permission-mode", "dontAsk",
            "--tools", "Read,Edit,Write,Glob,Grep,Bash",
            "--allowedTools", "Read,Edit,Write,Glob,Grep,Bash",
            "--disallowedTools", "mcp__*",
            "--strict-mcp-config", "--mcp-config", MCP_CONFIG_PATH,
            "--max-turns", str(max_turns),
            "--output-format", "json",
        ]
        log.info("Running claude: agent=%s model=%s effort=%s turns=%d ultracode=%s",
                 agent, model_alias, effort, max_turns, enable_ultracode)

    started = time.monotonic()
    try:
        result = subprocess.run(
            cmd,
            cwd=worktree_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_secs,
        )
        runtime_secs = time.monotonic() - started
        output = result.stdout + result.stderr

        agent_name = "Codex" if provider == "codex" else "Claude"

        # Diagnostic summary — surfaces runtime and output size so short/no-op
        # runs (rate-limited, sandbox failures) are visible in the log stream.
        log.info(
            "%s_run done cwd=%s model=%s returncode=%d stdout_bytes=%d stderr_bytes=%d runtime_secs=%.1f",
            agent_name.lower(), worktree_path,
            (codex_model if provider == "codex" else model_alias),
            result.returncode, len(result.stdout), len(result.stderr), runtime_secs,
        )
        if result.returncode == 0 and len(result.stdout.strip()) < 50:
            tail = (result.stdout + result.stderr)[-200:].replace("\n", " | ")
            log.warning("%s_run suspiciously short output tail=%r", agent_name.lower(), tail)

        # Probe worktree — did the agent actually produce a change?
        try:
            st = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=worktree_path, capture_output=True, text=True, timeout=10,
            )
            df = subprocess.run(
                ["git", "diff", "--numstat", "HEAD"],
                cwd=worktree_path, capture_output=True, text=True, timeout=10,
            )
            status_empty = not (st.stdout or "").strip()
            diff_empty = not (df.stdout or "").strip()
            if status_empty and diff_empty:
                cnt = RUN_CLAUDE_EMPTY_DIFF_COUNT.get(worktree_path, 0) + 1
                RUN_CLAUDE_EMPTY_DIFF_COUNT[worktree_path] = cnt
                tail = (result.stdout + result.stderr)[-200:].replace("\n", " | ")
                log.warning(
                    "EMPTY_DIFF_DETECTED_AFTER_AGENT agent=%s cwd=%s returncode=%d prompt_len=%d count=%d tail=%r",
                    agent_name.lower(), worktree_path, result.returncode,
                    len(prompt), cnt, tail,
                )
                if cnt >= 2:
                    log.warning(
                        "agent=%s empty-diff streak=%d at %s — downstream should rebuild prompt context (see claude-bot-go#23)",
                        agent_name.lower(), cnt, worktree_path,
                    )
            else:
                if worktree_path in RUN_CLAUDE_EMPTY_DIFF_COUNT:
                    RUN_CLAUDE_EMPTY_DIFF_COUNT.pop(worktree_path, None)
        except Exception as e:
            log.warning("agent diff probe failed: %s", e)

        # Log full agent output to job log (DEBUG level — visible in file but not console)
        log.debug("── %s output (returncode=%d, len=%d) ──\n%s",
                  agent_name, result.returncode, len(output), output[:8000])

        # Detect provider errors in output
        if any(code in output for code in ["1302", "1305", "1308", "1309", "1310",
                                            "1311", "1313", "1314", "1315",
                                            "1316", "1317", "1318", "1319", "1320", "1321"]):
            log.warning("Provider error detected in Claude output")
            log.debug("Provider error response (first 500 chars): %s", output[:500])
            try:
                d = json.loads(output.split('\n')[0] if '\n' in output else output)
                usage = d.get("usage", {})
                tok_in = usage.get("input_tokens", 0)
                tok_out = usage.get("output_tokens", 0)
            except Exception:
                tok_in, tok_out = 0, 0
            return False, output, tok_in, tok_out
        if "rate limit" in output.lower() or "429" in output or "quota" in output.lower():
            log.warning("Rate limit / quota error in Claude output")
            log.debug("Provider error response (first 500 chars): %s", output[:500])
            try:
                d = json.loads(output.split('\n')[0] if '\n' in output else output)
                usage = d.get("usage", {})
                tok_in = usage.get("input_tokens", 0)
                tok_out = usage.get("output_tokens", 0)
            except Exception:
                tok_in, tok_out = 0, 0
            return False, output, tok_in, tok_out

        if result.returncode != 0:
            log.warning("%s exited with returncode=%d", agent_name, result.returncode)
            try:
                d = json.loads(output.split('\n')[0] if '\n' in output else output)
                usage = d.get("usage", {})
                tok_in = usage.get("input_tokens", 0)
                tok_out = usage.get("output_tokens", 0)
            except Exception:
                tok_in, tok_out = 0, 0
            return False, output, tok_in, tok_out

        if provider == "codex":
            return True, output, 0, 0

        # Parse JSON result — treat error_max_turns as partial success (may have made changes)
        try:
            data = json.loads(result.stdout)
            subtype = data.get("subtype", "")
            is_error = data.get("is_error", False)
            num_turns = data.get("num_turns", 0)
            log.info("Claude finished: subtype=%s is_error=%s turns=%d", subtype, is_error, num_turns)
            if is_error and subtype not in ("error_max_turns",):
                log.warning("Claude reported error subtype=%s", subtype)
                return False, output, 0, 0
            usage = data.get("usage", {})
            token_input = usage.get("input_tokens", 0)
            token_output = usage.get("output_tokens", 0)
            log.info("Tokens: input=%d output=%d", token_input, token_output)
        except (json.JSONDecodeError, ValueError):
            token_input = 0
            token_output = 0

        return True, output, token_input, token_output

    except subprocess.TimeoutExpired:
        agent_name = "Codex" if provider == "codex" else "Claude"
        log.error("%s timed out after %ds", agent_name, timeout_secs)
        return False, "timeout", 0, 0


# ---------------------------------------------------------------------------
# Local verification
# ---------------------------------------------------------------------------

def run_local_tests(test_cmds: list[str], worktree_path: str) -> tuple[bool, str]:
    logs: list[str] = []
    log_section("LOCAL TESTS")
    for cmd in test_cmds:
        log.info("$ %s", cmd)
        try:
            result = subprocess.run(
                shlex.split(cmd),
                cwd=worktree_path,
                capture_output=True,
                text=True,
                timeout=600,
            )
            entry = f"$ {cmd}\nexit: {result.returncode}\n{result.stdout}\n{result.stderr}"
            logs.append(entry)
            log.debug("%s", entry[:3000])
            if result.returncode != 0:
                log.warning("Test FAILED: %s (exit %d)", cmd, result.returncode)
                return False, "\n".join(logs)
            log.info("  exit 0 ✓")
        except subprocess.TimeoutExpired:
            entry = f"$ {cmd}\ntimeout after 600s"
            logs.append(entry)
            log.warning("Test TIMEOUT: %s", cmd)
            return False, "\n".join(logs)
        except OSError as exc:
            entry = f"$ {cmd}\nOSError during subprocess creation: {exc}"
            logs.append(entry)
            log.error("Test subprocess FAILED to start: %s — %s", cmd, exc)
            return False, "\n".join(logs)
    return True, "\n".join(logs)


def truncate_log(text: str, max_chars: int = 12000) -> str:
    if len(text) <= max_chars:
        return text
    head = text[:4000]
    tail = text[-8000:]
    return f"{head}\n\n... (truncated) ...\n\n{tail}"


# ---------------------------------------------------------------------------
# AI review
# ---------------------------------------------------------------------------



def _call_reviewer_api(prompt: str, review_tier: str) -> tuple[dict | None, bool]:
    """Direct API call to reviewer model — guarantees JSON output, no multi-turn narrative.
    Returns (result, was_rate_limited)."""
    global _last_reviewer_tokens
    _last_reviewer_tokens = (0, 0)
    import urllib.request as _urllib_request
    env = os.environ.copy()
    token = env.get("ANTHROPIC_AUTH_TOKEN", "")
    base_url = env.get("ANTHROPIC_BASE_URL", "https://api.z.ai/api/anthropic").rstrip("/")
    if not token:
        return None
    model = REVIEW_MODEL  # always opus for review
    try:
        payload = json.dumps({
            "model": model,
            "max_tokens": 800,
            "messages": [{"role": "user", "content": prompt}],
        }).encode()
        req = _urllib_request.Request(
            f"{base_url}/v1/messages",
            data=payload,
            headers={"Content-Type": "application/json",
                     "x-api-key": token,
                     "anthropic-version": "2023-06-01"},
            method="POST",
        )
        with _urllib_request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        # Extract and store token usage
        usage = data.get("usage", {})
        tok_in = usage.get("input_tokens", 0)
        tok_out = usage.get("output_tokens", 0)
        _last_reviewer_tokens = (tok_in, tok_out)
        log.info("Reviewer API tokens: input=%d output=%d", tok_in, tok_out)
        text = data["content"][0]["text"].strip()
        log.info("Direct reviewer API returned %d chars", len(text))

        # Parse JSON — should be clean since we instructed JSON-only output
        text = re.sub(r"```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text).strip()
        # Direct parse
        try:
            result = json.loads(text)
            if "approved" in result:
                return result, False
        except json.JSONDecodeError:
            pass
        # Regex fallback
        m = re.search(r'\{.*?"approved".*?\}', text, re.DOTALL)
        if m:
            result = json.loads(m.group(0))
            if "approved" in result:
                return result, False
        log.warning("Direct reviewer API: JSON not parseable (len=%d): %r", len(text), text[:200])
        return None, False
    except Exception as e:
        error_text = str(e)
        was_rate_limited = "429" in error_text or "rate limit" in error_text.lower()
        log.warning("Direct reviewer API failed: %s", e)
        return None, was_rate_limited


def _filter_diff(diff: str) -> str:
    """Remove lockfiles, minified files, and generated files from diff to reduce noise and token usage."""
    import re as _re

    NOISE_PATTERNS = (
        r'diff --git.*\.(lock|lockb)$',
        r'diff --git.*/dist/.*$',
        r'diff --git.*/build/.*$',
        r'diff --git.*\.min\.(js|css)$',
        r'diff --git.*\.map$',
        r'diff --git.*package-lock\.json$',
        r'diff --git.*yarn\.lock$',
        r'diff --git.*bun\.lock$',
        r'diff --git.*pnpm-lock\.yaml$',
    )

    lines = diff.split('\n')
    result_lines = []
    skip = False
    skipped_files = []

    for line in lines:
        if line.startswith('diff --git'):
            skip = any(_re.search(pat, line) for pat in NOISE_PATTERNS)
            if skip:
                # Extract filename for summary
                m = _re.search(r'b/(.*)', line)
                if m:
                    skipped_files.append(m.group(1))
        if not skip:
            result_lines.append(line)

    filtered = '\n'.join(result_lines)
    if skipped_files:
        filtered += f"\n\n[Filtered {len(skipped_files)} noise file(s): {', '.join(skipped_files[:5])}]"

    return filtered


def run_ai_review(worktree_path: str, base_branch: str, title: str,
                  issue_number: int, model_alias: str, effort: str,
                  review_tier: str, repo_cfg: dict, job: sqlite3.Row) -> tuple[dict | None, bool]:
    # Fetch to ensure origin refs are present in the worktree
    git(["fetch", "origin"], cwd=worktree_path, check=False)
    # Try origin/<base_branch> first; fall back to local <base_branch>
    for ref in [f"origin/{base_branch}", base_branch]:
        result = subprocess.run(
            ["git", "merge-base", ref, "HEAD"],
            capture_output=True, text=True, cwd=worktree_path,
        )
        if result.returncode == 0:
            base_sha = result.stdout.strip()
            break
    else:
        log.warning("Could not find merge-base for review — diffing entire HEAD")
        base_sha = git(["rev-list", "--max-parents=0", "HEAD"], cwd=worktree_path)

    diff = git(["diff", f"{base_sha}...HEAD"], cwd=worktree_path)
    if not diff.strip():
        log.warning("Empty diff — skipping review")
        return {"approved": True, "severity": "none", "summary": "Empty diff", "findings": [], "merge_risk": "low"}, False

    max_diff = 30000
    if len(diff) > max_diff:
        diff = diff[:max_diff] + "\n\n... (diff truncated)"

    diff = _filter_diff(diff)

    agent = "deep-reviewer" if review_tier == "deep" else "reviewer"

    # Build review prompt
    review_prompt = (
        f"You are a strict code reviewer. Respond with ONLY a JSON object, no other text, "
        f"no markdown, no explanation.\n\n"
        f"Review this PR diff for merge safety.\n\n"
        f"Issue #{issue_number}: {title}\n\n"
        f"Blocking criteria:\n"
        f"- CI bypass or weakened tests\n"
        f"- Secret exposure\n"
        f"- Unrelated large refactor\n"
        f"- Public API break not in the issue\n"
        f"- Security-sensitive code without guardrails\n\n"
        f"Diff:\n{diff}\n\n"
        f"Respond with ONLY this JSON (no other text):\n"
        f'{{"approved": true/false, "severity": "none"/"low"/"medium"/"high", '
        f'"summary": "one sentence", "findings": [], "merge_risk": "low"/"medium"/"high"}}'
    )

    # Use direct API call instead of --agent to guarantee JSON output
    # --agent reviewer does multi-turn conversation and returns narrative text, not JSON
    any_rate_limited = False

    review_result, was_rl = _call_reviewer_api(review_prompt, review_tier)
    any_rate_limited = any_rate_limited or was_rl
    if review_result is not None:
        return review_result, False

    # Fallback: simpler prompt, still direct API (no --agent to avoid narrative output)
    log.warning("Direct reviewer API failed, trying simplified fallback")
    simple_prompt = (
        f'Review this diff. Respond with ONLY JSON: {{"approved": true, "severity": "none", "summary": "...", "findings": [], "merge_risk": "low"}}\n\n'
        f"Issue #{issue_number}: {title}\n\nDiff (first 5000 chars):\n{diff[:5000]}"
    )
    review_result, was_rl = _call_reviewer_api(simple_prompt, review_tier)
    any_rate_limited = any_rate_limited or was_rl
    if review_result is not None:
        return review_result, False

    # All reviewer API attempts failed — return None with rate-limit flag so caller can decide
    if any_rate_limited:
        log.warning("All reviewer API attempts failed due to rate limit — not auto-approving")
    else:
        log.warning("All reviewer API attempts failed — caller will retry or mark max-retry")
    return None, any_rate_limited


# ---------------------------------------------------------------------------
# Failure diagnosis and GitHub issue comment
# ---------------------------------------------------------------------------

DIAGNOSIS_PROMPT = """\
You are a developer assistant reviewing an automated bot failure.

Repository: {repo}
Issue: #{issue_number} — {title}
Stage: {stage}
Retry count: {retry_count}
Error:
{error}

Diagnose the root cause in 2-3 sentences. Then suggest the single most likely fix.
Be concrete: name files, functions, or commands if relevant.
Return plain text, no JSON.
"""


def diagnose_failure(repo: str, issue_number: int, title: str,
                     stage: str, retry_count: int, error: str) -> str:
    """Call DEFAULT_AI_MODEL to diagnose a job failure. Returns plain text."""
    prompt = DIAGNOSIS_PROMPT.format(
        repo=repo, issue_number=issue_number, title=title,
        stage=stage, retry_count=retry_count,
        error=error[:1500],
    )
    env = os.environ.copy()
    token = env.get("ANTHROPIC_AUTH_TOKEN", "")
    base_url = env.get("ANTHROPIC_BASE_URL", "https://api.z.ai/api/anthropic").rstrip("/")
    if not token:
        return ""
    try:
        import urllib.request
        payload = json.dumps({
            "model": DEFAULT_AI_MODEL,
            "max_tokens": 300,
            "messages": [{"role": "user", "content": prompt}],
        }).encode()
        req = urllib.request.Request(
            f"{base_url}/v1/messages",
            data=payload,
            headers={"Content-Type": "application/json",
                     "x-api-key": token,
                     "anthropic-version": "2023-06-01"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
        return data["content"][0]["text"].strip()
    except Exception as e:
        log.debug("Diagnosis AI call failed: %s", e)
        return ""


def post_failure_comment(repo: str, issue_number: int, stage: str,
                          retry_count: int, error: str, diagnosis: str):
    """Post a diagnostic comment to the GitHub issue."""
    error_preview = error[:800] if error else "(no error details)"
    diag_section = f"\n**Diagnosis:**\n{diagnosis}\n" if diagnosis else ""
    body = (
        f"🤖 **Automated bot could not complete this issue** after {retry_count} attempt(s).\n\n"
        f"**Failed at stage:** `{stage}`\n"
        f"{diag_section}\n"
        f"**Last error:**\n```\n{error_preview}\n```\n\n"
        f"Please review the issue description and add more detail, "
        f"or re-add the `claude` label once it is clarified."
    )
    gh([
        "issue", "comment", str(issue_number),
        "--repo", repo,
        "--body", body,
    ], check=False)

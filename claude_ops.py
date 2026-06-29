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

log = logging.getLogger("claude_ops")

from git_ops import git, gh

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

JOB_HARD_TIMEOUT_SECS = int(os.environ.get("JOB_HARD_TIMEOUT_SECS", "2700"))  # 45 min
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
MCP_CONFIG_PATH = os.environ.get("MCP_CONFIG_PATH", "/srv/claude-bot/empty-mcp.json")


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
) -> tuple[bool, str, int, int]:
    """Run claude -p and return (success, output_text, token_input, token_output)."""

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

    try:
        result = subprocess.run(
            cmd,
            cwd=worktree_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_secs,
        )
        output = result.stdout + result.stderr

        # Log full Claude output to job log (DEBUG level — visible in file but not console)
        log.debug("── Claude output (returncode=%d, len=%d) ──\n%s",
                  result.returncode, len(output), output[:8000])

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
            log.warning("Claude exited with returncode=%d", result.returncode)
            try:
                d = json.loads(output.split('\n')[0] if '\n' in output else output)
                usage = d.get("usage", {})
                tok_in = usage.get("input_tokens", 0)
                tok_out = usage.get("output_tokens", 0)
            except Exception:
                tok_in, tok_out = 0, 0
            return False, output, tok_in, tok_out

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
        log.error("Claude timed out after %ds", timeout_secs)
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

def _call_reviewer_api(prompt: str, review_tier: str) -> dict | None:
    """Direct API call to reviewer model — guarantees JSON output, no multi-turn narrative."""
    import urllib.request as _urllib_request
    env = os.environ.copy()
    token = env.get("ANTHROPIC_AUTH_TOKEN", "")
    base_url = env.get("ANTHROPIC_BASE_URL", "https://api.z.ai/api/anthropic").rstrip("/")
    if not token:
        return None
    model = "glm-5.2" if review_tier == "deep" else "glm-5.2"  # always opus for review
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
        text = data["content"][0]["text"].strip()
        log.info("Direct reviewer API returned %d chars", len(text))

        # Parse JSON — should be clean since we instructed JSON-only output
        text = re.sub(r"```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text).strip()
        # Direct parse
        try:
            result = json.loads(text)
            if "approved" in result:
                return result
        except json.JSONDecodeError:
            pass
        # Regex fallback
        m = re.search(r'\{.*?"approved".*?\}', text, re.DOTALL)
        if m:
            result = json.loads(m.group(0))
            if "approved" in result:
                return result
        log.warning("Direct reviewer API: JSON not parseable (len=%d): %r", len(text), text[:200])
        return None
    except Exception as e:
        log.warning("Direct reviewer API failed: %s", e)
        return None


def run_ai_review(worktree_path: str, base_branch: str, title: str,
                  issue_number: int, model_alias: str, effort: str,
                  review_tier: str, repo_cfg: dict, job: sqlite3.Row) -> dict | None:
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
        return {"approved": True, "severity": "none", "summary": "Empty diff", "findings": [], "merge_risk": "low"}

    max_diff = 30000
    if len(diff) > max_diff:
        diff = diff[:max_diff] + "\n\n... (diff truncated)"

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
    review_result = _call_reviewer_api(review_prompt, review_tier)
    if review_result is not None:
        return review_result

    # Fallback to --agent if direct API fails
    log.warning("Direct reviewer API failed, falling back to --agent")
    success, output, _, _ = run_claude(
        prompt=review_prompt,
        worktree_path=worktree_path,
        model_alias="opus",
        effort=effort,
        agent=agent,
        max_turns=5,
        repo_cfg=repo_cfg,
        job=job,
    )

    if not success:
        return None

    # Multi-strategy JSON extraction from Claude output
    # Strategy 1: parse the outer Claude JSON envelope, get result field
    raw_result = output
    try:
        envelope = json.loads(output)
        raw_result = envelope.get("result") or output
    except (json.JSONDecodeError, ValueError):
        pass

    # Strategy 2: strip ALL markdown fences and surrounding text
    import re as _re
    # Remove ```json ... ``` or ``` ... ```
    cleaned = _re.sub(r"```(?:json)?\s*", "", raw_result)
    cleaned = _re.sub(r"```\s*", "", cleaned).strip()

    # Strategy 3: try direct parse
    for candidate in [cleaned, raw_result, output]:
        candidate = str(candidate).strip()
        try:
            data = json.loads(candidate)
            if isinstance(data, dict) and "approved" in data:
                return data
        except (json.JSONDecodeError, ValueError):
            pass

    # Strategy 4: find first {...} block containing "approved" using regex
    for text in [cleaned, raw_result, output]:
        # Greedy search for outermost JSON object with "approved"
        for m in _re.finditer(r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)?"approved"[^{}]*\}', str(text), _re.DOTALL):
            try:
                data = json.loads(m.group(0))
                if "approved" in data:
                    return data
            except (json.JSONDecodeError, ValueError):
                continue

    # Strategy 5: keyword heuristic — if "approved" in text without blocking signals
    lower = str(raw_result).lower()
    has_approved = '"approved": true' in lower or '"approved":true' in lower
    has_rejected = '"approved": false' in lower or '"approved":false' in lower or "blocking" in lower
    if has_approved and not has_rejected:
        log.warning("Review: synthesising approval from keyword match (len=%d)", len(str(raw_result)))
        return {"approved": True, "severity": "none",
                "summary": str(raw_result)[:200], "findings": [], "merge_risk": "low"}
    if has_rejected:
        log.warning("Review: synthesising rejection from keyword match")
        return {"approved": False, "severity": "medium",
                "summary": str(raw_result)[:200], "findings": [], "merge_risk": "medium"}

    log.warning("Review: all JSON extraction strategies failed (len=%d)", len(str(raw_result)))
    return None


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
    """Call glm-5-turbo to diagnose a job failure. Returns plain text."""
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
            "model": "glm-5.2",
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

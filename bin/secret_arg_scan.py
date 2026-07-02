#!/usr/bin/env python3
"""
Secret-argument security scanner (issue #170).

Detects credentials passed via *process arguments* — which are visible in
``ps aux``, ``/proc/*/cmdline`` and ``journalctl`` — instead of via environment
variables. The bot self-modifies its own code, so without a gate a token leak
can silently reach a merged PR and persist in git history forever. This scanner
runs in CI and as a local preflight check to catch that class of regression.

What it scans
-------------
Python sources (AST-based, low false-positive rate):
  * ``subprocess.run`` / ``Popen`` / ``check_output`` / ``call`` / ``check_call``
    calls whose command list contains:
      - a secret-flag (``--token``, ``--password``, ``-p``, ``--api-key``,
        ``--secret``, ``--auth-token``, ``--bearer``, ``--passwd``,
        ``--access-key``, ``--private-key``, …) followed by a *non-literal*
        value (a variable / f-string / call) — i.e. ``--token $TOKEN``; or
      - a secret-named identifier (``token``/``GH_TOKEN``/``api_key``/…)
        placed *directly* in the command list.

Shell sources (regex-based):
  * secret-flags taking a variable value (``--token "$X"``, ``-p $PASSWORD``);
  * ``printenv`` (dumps every env var, including secrets); and
  * ``set -x`` / ``set -o xtrace`` debug tracing, which echoes every executed
    command (and its secret args) to stderr/journalctl.

Exit status: 0 when clean, 1 on the first violation. No third-party deps.

Usage:
    python3 bin/secret_arg_scan.py            # scan repo root (default globs)
    python3 bin/secret_arg_scan.py PATH ...   # scan specific files/dirs
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Repositories root = parent of bin/.
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_PYTHON_GLOBS = ("*.py", "bin/*.py", "tests/*.py")
DEFAULT_SHELL_GLOBS = ("bin/*.sh", "*.sh")

# ---------------------------------------------------------------------------
# Pattern definitions
# ---------------------------------------------------------------------------

# subprocess.* call attributes we inspect. Matched as ast.Attribute(attr=…)
# regardless of the object name so `subprocess.run`, `_sp.run`, `sp.run` all
# resolve (this codebase uses `import subprocess as _sp` in one place).
SUBPROCESS_CALL_ATTRS = frozenset({
    "run", "Popen", "check_output", "call", "check_call",
})

# Flags whose sole purpose is to receive a secret value on the command line.
# Matched case-insensitively, exact (so `-p` and `--token` hit, but plain
# `--repo` / `--base` / `-n` / `-u` do not). Short forms are listed only when
# they are unambiguously credential-bearing in the tools this bot shells out to.
SECRET_FLAG_RE = re.compile(
    r"""^(?:
        --?(?:token|tokens|password|passwd|secret|secret-?key)
      | --?(?:api[-_]?key|access[-_]?key|auth[-_]?token|bearer(?:[-_]?token)?)
      | --?(?:private[-_]?key|client[-_]?secret|refresh[-_]?token|credentials?)
      | --?(?:with[-_]?token|github[-_]?token|gh[-_]?token|npm[-_]?token)
      | -p$                                  # sshpass/scp/pip -p <password>
    )$""",
    re.IGNORECASE | re.VERBOSE,
)

# Identifier substrings that signal a credential-bearing variable. Used to flag
# a bare Name placed directly in a command list. Anchored loosely; the
# counter-suffix denylist below removes token-*count* names.
SECRET_NAME_RE = re.compile(
    r"(token|password|passwd|secret|api_?key|access_?key|auth_?token|"
    r"private_?key|bearer|credential)",
    re.IGNORECASE,
)

# Suffixes that indicate a *metric* name (token_input, tokens_today, …) rather
# than a credential. Excludes them from the bare-Name rule so usage counters in
# notify/watchdog code don't trip the scanner.
COUNTER_SUFFIX_RE = re.compile(
    r"(_input|_output|_count|_today|_used|_limit|_budget|_total|_threshold|"
    r"_report|_warn|_warning|usage|_cost|s)$",  # trailing `s` → "...tokens"
    re.IGNORECASE,
)

# Shell secret-flag + variable-value, e.g.  --token "$GH_TOKEN"  /  -p $PASSWORD
# Also catches inline forms like --token=$TOKEN.
SHELL_SECRET_FLAG_RE = re.compile(
    r"""(?:--?(?:token|tokens|password|passwd|secret|secret-?key|
                api[-_]?key|access[-_]?key|auth[-_]?token|bearer(?:[-_]?token)?|
                private[-_]?key|client[-_]?secret|refresh[-_]?token|credentials?|
                with[-_]?token|github[-_]?token|gh[-_]?token|npm[-_]?token)
        ) (?:=)? \s* ['"]? [\$`]""",
    re.IGNORECASE | re.VERBOSE,
)
# Tools whose `-p` short flag is unambiguously a password (not mkdir/cp/pip
# "parents"/"preserve"). Used to disambiguate `-p $VAR` from `mkdir -p $DIR`.
PASSWORD_P_TOOLS_RE = re.compile(
    r"\b(?:sshpass|mysql|mysqldump|mysqladmin|psql|pg_dump|pg_restore|"
    r"isql|sqlplus|redis-cli)\b",
)

# Shell debug tracing / env dump that leaks secrets into logs.
SHELL_XTRACE_RE = re.compile(r"(?:^|[\s;&|])set\s+(?:-x\b|--?o\s+xtrace\b)")
SHELL_PRINTENV_RE = re.compile(r"(?:^|[\s;&|])printenv\b")


# ---------------------------------------------------------------------------
# Violation container
# ---------------------------------------------------------------------------

class Violation(Exception):
    """A single scan finding. Carries file:line + human-readable reason."""

    def __init__(self, path: Path, lineno: int, reason: str):
        super().__init__(f"{path}:{lineno}: {reason}")
        self.path = path
        self.lineno = lineno
        self.reason = reason


# ---------------------------------------------------------------------------
# Python AST scanning
# ---------------------------------------------------------------------------

def _is_subprocess_call(node: ast.Call) -> bool:
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr in SUBPROCESS_CALL_ATTRS
    )


def _const_str(node) -> str | None:
    """Return the string value of a Str/Constant node, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _name_is_secretish(name: str) -> bool:
    if not name or name.lower() == "key":      # `key` too generic (loop var)
        return False
    if not SECRET_NAME_RE.search(name):
        return False
    if COUNTER_SUFFIX_RE.search(name):         # token_input, tokens_today, …
        return False
    return True


def _inspect_cmd_list(elts: list, path: Path, lineno: int) -> None:
    """Raise Violation if a list-literal command contains a secret."""
    for i, elt in enumerate(elts):
        # Case 1: secret-flag followed by a non-literal value (--token $T).
        flag = _const_str(elt)
        if flag is not None and SECRET_FLAG_RE.match(flag):
            nxt = elts[i + 1] if i + 1 < len(elts) else None
            if nxt is not None and _const_str(nxt) is None:
                # The value is a variable/f-string/call → secret on argv.
                kind = type(nxt).__name__
                raise Violation(
                    path, lineno,
                    f"secret value passed as CLI argument after {flag!r} "
                    f"(value is {kind}, not a literal). Pass secrets via env "
                    f"vars instead (e.g. env={{'GH_TOKEN': ...}}).",
                )
        # Case 2: a secret-named identifier placed directly in the argv list.
        if isinstance(elt, ast.Name) and _name_is_secretish(elt.id):
            raise Violation(
                path, lineno,
                f"credential-named variable {elt.id!r} placed directly in a "
                f"subprocess command list — it would appear in /proc/cmdline. "
                f"Pass it via an env var instead.",
            )


def scan_python(path: Path) -> None:
    src = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError as e:
        # A syntax error is a separate problem surfaced by `py_compile` in CI;
        # don't conflate it with a secret-arg finding.
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not _is_subprocess_call(node):
            continue
        if not node.args:
            continue
        cmd = node.args[0]
        # Only literal command lists are introspectable. `subprocess.run(args)`
        # or `["gh"] + list(argv)` are skipped — their contents are not knowable
        # statically without interprocedural analysis.
        if isinstance(cmd, ast.List):
            _inspect_cmd_list(cmd.elts, path, node.lineno)


# ---------------------------------------------------------------------------
# Shell scanning
# ---------------------------------------------------------------------------

def _strip_shell_comments(line: str) -> str:
    """Return the code portion of a shell line (drop trailing # comment).

    Naive w.r.t. # inside strings, but sufficient for flag scanning — secret
    flags inside a quoted heredoc/comment are not an active leak.
    """
    in_single = in_double = False
    for i, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:i]
    return line


def scan_shell(path: Path) -> None:
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        code = _strip_shell_comments(raw)
        if not code.strip():
            continue
        if SHELL_SECRET_FLAG_RE.search(code):
            raise Violation(
                path, lineno,
                "shell command passes a credential via a --token/--password/"
                "style flag with a variable value — visible in ps/journalctl. "
                "Export it as an env var instead.",
            )
        # `-p <password>` is only a credential for DB/sshpass tools; for
        # mkdir/cp/pip it means "parents"/"preserve", so require tool context.
        if (
            PASSWORD_P_TOOLS_RE.search(code)
            and re.search(r"(?:^|[\s;&|])\-p(?:\s|=)", code)
        ):
            raise Violation(
                path, lineno,
                "password passed to a db/sshpass tool via `-p <value>` — "
                "visible in ps/journalctl. Use a ~/.my.cnu / PGPASSWORD / "
                "SSHPASS env var instead.",
            )
        if SHELL_PRINTENV_RE.search(code):
            raise Violation(
                path, lineno,
                "`printenv` dumps the entire environment (including secrets) "
                "to stdout/logs.",
            )
        if SHELL_XTRACE_RE.search(code):
            raise Violation(
                path, lineno,
                "`set -x`/xtrace echoes every command line (and any secret "
                "args) to stderr/journalctl. Avoid in secret-handling scripts.",
            )


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def _expand(globs: tuple[str, ...], root: Path) -> list[Path]:
    out: list[Path] = []
    for g in globs:
        for p in root.glob(g):
            if p.is_file() and "__pycache__" not in p.parts:
                out.append(p)
    # De-duplicate while preserving order.
    seen = set()
    uniq = []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return sorted(uniq)


def scan_paths(paths: list[Path]) -> None:
    for path in paths:
        if not path.exists():
            continue
        if path.suffix == ".py":
            scan_python(path)
        elif path.suffix == ".sh":
            scan_shell(path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument(
        "paths", nargs="*", type=Path,
        help="Files/dirs to scan. Defaults to the repo-root Python + shell "
             "sources named in issue #170 (worker/git_ops/claude_ops and bin/*.sh).",
    )
    args = parser.parse_args(argv)

    targets: list[Path] = []
    if args.paths:
        for p in args.paths:
            if p.is_dir():
                targets.extend(p.rglob("*.py"))
                targets.extend(p.rglob("*.sh"))
            else:
                targets.append(p)
    else:
        targets = _expand(DEFAULT_PYTHON_GLOBS, REPO_ROOT)
        targets += _expand(DEFAULT_SHELL_GLOBS, REPO_ROOT)

    # Exclude this scanner itself: its own regex/string constants legitimately
    # reference the flag names we detect, and it contains no subprocess calls.
    self_path = Path(__file__).resolve()
    targets = [t for t in targets if t.resolve() != self_path]

    try:
        scan_paths(targets)
    except Violation as v:
        print(f"SECURITY VIOLATION: {v}", file=sys.stderr)
        print(
            "\nSecrets must be passed via environment variables, never as CLI "
            "arguments (they are visible via `ps aux`, /proc/*/cmdline and "
            "journalctl). See issue #170.",
            file=sys.stderr,
        )
        return 1
    print(f"secret-arg scan: OK ({len(targets)} file(s) checked)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env bash
# bash-guard.sh — Minimal blocklist for fully autonomous development.
# Only blocks operations that could cause irreversible damage outside the worktree.
# Exit 2 = block. Exit 0 = allow.
set -euo pipefail

INPUT="$(cat)"
CMD="$(printf '%s' "$INPUT" | jq -r '.tool_input.command // .tool_input.cmd // ""' 2>/dev/null || true)"

if [ -z "$CMD" ]; then
    echo "Blocked: empty Bash command" >&2
    exit 2
fi

CMD_ONE_LINE="$(printf '%s' "$CMD" | tr '\n' ' ')"

# Hard blocks — irreversible operations outside the worktree only
BLOCK_PATTERNS=(
    # Git remote state changes (worker owns these)
    '(^|[;&|[:space:]])git[[:space:]]+(push|commit|tag|worktree)([[:space:]]|$)'
    '(^|[;&|[:space:]])git[[:space:]]+reset[[:space:]]+--hard'
    '(^|[;&|[:space:]])git[[:space:]]+clean[[:space:]]+-fd'
    # GitHub destructive ops
    '(^|[;&|[:space:]])gh[[:space:]]+pr[[:space:]]+merge'
    '(^|[;&|[:space:]])gh[[:space:]]+repo[[:space:]]+delete'
    '(^|[;&|[:space:]])gh[[:space:]]+secret'
    # Package publishing
    '(npm|bun|pnpm|yarn)[[:space:]]+publish'
    # Secret exfiltration
    'ANTHROPIC_AUTH_TOKEN|GITHUB_TOKEN|GH_TOKEN|NPM_TOKEN|PRIVATE_KEY'
    '/dev/tcp/'
    # Catastrophic filesystem ops outside worktree
    'rm[[:space:]]+-rf[[:space:]]+/'
    'rm[[:space:]]+-rf[[:space:]]+~'
)

for pat in "${BLOCK_PATTERNS[@]}"; do
    if printf '%s' "$CMD_ONE_LINE" | grep -Eiq "$pat"; then
        echo "Blocked unsafe command: $CMD" >&2
        exit 2
    fi
done

# Everything else is allowed — including npm/bun/pip install, ssh, curl, etc.
exit 0

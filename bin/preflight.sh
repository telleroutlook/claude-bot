#!/usr/bin/env bash
# bin/preflight.sh — startup invariant self-check (issue #12).
#
# Verifies the environment the bot depends on before it can do useful work:
#   1. claudebot owns & can write db.sqlite3, repos/*.git/objects, worktrees/*,
#      logs/, watchdog/; and can read (read-only) /etc/claude-bot/claude-bot.env.
#   2. sudoers entry for `systemctl is-active claude-scheduler` is present,
#      `gh auth status` is ok, and `git --version` works.
#   3. repos.yml parses and every enabled full-mode repo has an existing
#      bare_repo_path.
#   4. schema_migrations.version matches the max migration version on disk.
#
# Exits 0 on a healthy environment, non-zero with a clear summary otherwise.
# Every result (pass + fail) is appended to
# /srv/claude-bot/watchdog/preflight.log by db.preflight().
#
# Usable from CI and self-update.sh:
#   * Production / self-update:  bash bin/preflight.sh
#   * CI (no /srv, no sudo/gh):  PREFLIGHT_CONFIG_ONLY=1 bash bin/preflight.sh
#     — only validates that repos.yml parses.
set -uo pipefail

# Source the bot env file (if present) so that GH_TOKEN and other vars are
# available to capability checks (gh auth status, etc.).  This mirrors what
# the systemd services do via EnvironmentFile=.
_ENV_FILE="${PREFLIGHT_ENV_FILE:-/etc/claude-bot/claude-bot.env}"
if [ -f "$_ENV_FILE" ]; then
  # shellcheck disable=SC1090
  set -a && . "$_ENV_FILE" && set +a
fi

# Resolve the source root (parent of bin/). In production this is
# /srv/claude-bot; in a CI checkout it is the repo root — either way repos.yml
# and migrations/ live next to db.py.
SRC_DIR="${PREFLIGHT_SRC_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
PYTHON="${PYTHON:-python3}"

# Default config + migrations to SRC_DIR-relative so the same script works on
# the VPS (/srv/claude-bot) and in a CI checkout. Overridable per call.
export REPOS_CONFIG_PATH="${REPOS_CONFIG_PATH:-$SRC_DIR/repos.yml}"
export MIGRATIONS_DIR="${MIGRATIONS_DIR:-$SRC_DIR/migrations}"

PYTHONPATH="$SRC_DIR${PYTHONPATH:+:$PYTHONPATH}" \
  "$PYTHON" -c 'import sys; sys.path.insert(0, "'"$SRC_DIR"'"); import db; sys.exit(db.preflight_cli())'

#!/usr/bin/env bash
# tests/test_self_update.sh — unit tests for the self-update DEPLOY GATE.
#
# bin/self-update.sh is written to be sourced: it only runs main() when
# executed directly, so we can drive the gate function (check_gate) against
# synthetic databases and assert which conditions block a deploy.
#
# These tests cover the safety-critical behaviour: the bot must NEVER deploy
# while a job is running, while a low-priority job is waiting, while a provider
# is rate-limited, within the anti-flap window, or while a self-edit lock is
# held — and must fail CLOSED when the DB cannot be queried.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../bin/self-update.sh"

PASS=0
FAIL=0
ok()  { echo "PASS: $1"; PASS=$((PASS + 1)); }
bad() { echo "FAIL: $1"; FAIL=$((FAIL + 1)); }

# Build a fresh temp DB + log dir. Echoes the temp dir path.
setup() {
    local tmp
    tmp="$(mktemp -d)"
    mkdir -p "$tmp/watchdog"
    sqlite3 "$tmp/db.sqlite3" "
        CREATE TABLE jobs (state TEXT, priority INTEGER);
        CREATE TABLE provider_account_state (provider TEXT, status TEXT);
        CREATE TABLE self_edit_locks (status TEXT);
        INSERT INTO provider_account_state(provider, status) VALUES ('zai-glm', 'ok');
    "
    echo "$tmp"
}

# Run check_gate against $1 (a temp dir produced by setup) with all paths
# redirected into it. Returns the gate's exit status (0 = deploy, 1 = skip).
gate_status() {
    local tmp="$1"
    (
        set -euo pipefail
        export DB_PATH="$tmp/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$tmp/watchdog"
        export SELF_UPDATE_LOG_FILE="$tmp/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$tmp/watchdog/self-update.last"
        export SELF_UPDATE_LOCK_FILE="$tmp/watchdog/self-update.lock"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        if check_gate; then exit 0; else exit 1; fi
    )
}

assert_deploy()  { if gate_status "$1"; then ok "$2"; else bad "$2 (expected DEPLOY, got SKIP)"; fi; }
assert_skip()    { if gate_status "$1"; then bad "$2 (expected SKIP, got DEPLOY)"; else ok "$2"; fi; }

echo "── self-update deploy gate tests ──"

# 1. Idle + healthy → deploy.
T="$(setup)";                                    assert_deploy "$T" "idle and healthy deploys"

# 2. A running job blocks.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO jobs(state,priority) VALUES('running',100);"
assert_skip "$T" "running job blocks deploy"

# 3. A low-priority pending job blocks.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO jobs(state,priority) VALUES('pending',10);"
assert_skip "$T" "low-priority pending job blocks deploy"

# 4. A low-priority fixing job blocks.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO jobs(state,priority) VALUES('fixing',49);"
assert_skip "$T" "low-priority fixing job blocks deploy"

# 5. A high-priority pending job does NOT block.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO jobs(state,priority) VALUES('pending',50);"
assert_deploy "$T" "priority-50 pending job still deploys"

# 6. A rate-limited provider blocks.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "UPDATE provider_account_state SET status='rate_limited' WHERE provider='zai-glm';"
assert_skip "$T" "rate-limited provider blocks deploy"

# 7. Anti-flap: a deploy < 10 min ago blocks.
T="$(setup)"
sqlite3 "$T/db.sqlite3" >/dev/null  # ensure DB exists
echo "$(( $(date +%s) - 60 ))" > "$T/watchdog/self-update.last"
assert_skip "$T" "anti-flap blocks deploy within window"

# 8. Anti-flap: a deploy > 10 min ago does NOT block.
T="$(setup)"
echo "$(( $(date +%s) - 601 ))" > "$T/watchdog/self-update.last"
assert_deploy "$T" "deploy proceeds after anti-flap window"

# 9. An active self-edit lock blocks.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO self_edit_locks(status) VALUES('active');"
assert_skip "$T" "active self-edit lock blocks deploy"

# 10. Fail closed: no DB file present → SKIP (never deploy blind).
T="$(mktemp -d)"; mkdir -p "$T/watchdog"
assert_skip "$T" "missing DB fails closed (skip)"

echo "──"
echo "results: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]

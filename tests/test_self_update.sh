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

# ── Tests for issue #63: NO-OP misfire after manual git pull ──────────────
#
# These tests verify that self-update.sh detects when a manual `git pull`
# advanced the source repo but the code was never actually deployed to the
# live directory. The NO-OP check must compare HEAD against the *last
# deployed* commit, not just HEAD vs origin/main.

echo ""
echo "── issue #63: NO-OP misfire after manual git pull ──"

# Helper: create a real git repo at $1/src with two commits.
# Sets HEAD and origin/main independently to simulate any combination.
#
# Outputs (as space-separated on stdout):
#   $sha_a  $sha_b
# Callers can split with read.
setup_two_commits() {
    local tmp="$1"
    mkdir -p "$tmp/src"
    git -C "$tmp/src" init -q
    git -C "$tmp/src" commit --allow-empty -q -m "commit A"
    local sha_a
    sha_a=$(git -C "$tmp/src" rev-parse HEAD)
    echo "file_b" > "$tmp/src/file_b"
    git -C "$tmp/src" add file_b
    git -C "$tmp/src" commit -q -m "commit B"
    local sha_b
    sha_b=$(git -C "$tmp/src" rev-parse HEAD)
    # Create origin as a bare clone so fetch works
    git -C "$tmp/src" clone --bare . "$tmp/src/.origin" 2>/dev/null || true
    git -C "$tmp/src" remote remove origin 2>/dev/null || true
    git -C "$tmp/src" remote add origin "$tmp/src/.origin" 2>/dev/null || true
    echo "$sha_a $sha_b"
}

# Helper: set up source repo, deployed-head file, then run self-update in
# DRY_RUN mode. Returns 0 if the script would proceed past the NO-OP check
# (logs UPDATE AVAILABLE or reaches the gate), 1 if it NO-OPs.
needs_deploy() {
    local tmp="$1"
    local deployed_sha="$2"    # may be empty string → no deployed_head file
    local want_head="$3"       # commit we want HEAD (main) to point to
    local want_remote="$4"      # commit we want origin/main to point to

    # Create repo with two real commits, then position HEAD/origin
    local shas sha_a sha_b
    shas=$(setup_two_commits "$tmp")
    read -r sha_a sha_b <<< "$shas"

    # Map symbolic names to actual SHAs
    case "$deployed_sha" in A) deployed_sha="$sha_a" ;; B) deployed_sha="$sha_b" ;; esac
    case "$want_head" in A) want_head="$sha_a" ;; B) want_head="$sha_b" ;; esac
    case "$want_remote" in A) want_remote="$sha_a" ;; B) want_remote="$sha_b" ;; esac

    # Write the deployed-head file (or ensure it doesn't exist)
    if [ -n "$deployed_sha" ]; then
        printf '%s' "$deployed_sha" > "$tmp/watchdog/self-update.deployed-head"
    else
        rm -f "$tmp/watchdog/self-update.deployed-head"
    fi

    # Push both refs to the bare "origin" so fetch can see them
    git -C "$tmp/src/.origin" update-ref refs/heads/main "$want_remote"

    # Set local HEAD
    git -C "$tmp/src" checkout -q -b main 2>/dev/null || true
    git -C "$tmp/src" reset --hard "$want_head" 2>/dev/null

    # Run self-update.sh in DRY_RUN and capture log
    local log_output
    log_output=$(
        (
            set -euo pipefail
            export DRY_RUN=1
            export DB_PATH="$tmp/db.sqlite3"
            export SELF_UPDATE_LOG_DIR="$tmp/watchdog"
            export SELF_UPDATE_LOG_FILE="$tmp/watchdog/self-update.log"
            export SELF_UPDATE_STATE_FILE="$tmp/watchdog/self-update.last"
            export SELF_UPDATE_DEPLOYED_HEAD_FILE="$tmp/watchdog/self-update.deployed-head"
            export SELF_UPDATE_LOCK_FILE="$tmp/watchdog/self-update.lock"
            export SELF_UPDATE_SRC_REPO="$tmp/src"
            export SELF_UPDATE_DEPLOY_DIR="$tmp/deploy"
            export SELF_UPDATE_ANTIFLAP_SEC=0
            # shellcheck source=/dev/null
            source "$SCRIPT"
            main
        ) 2>&1 || true
    )

    # If the log contains "NO-OP" → does NOT need deploy
    if echo "$log_output" | grep -q "NO-OP"; then
        return 1
    fi
    return 0
}

# 11. HEAD == origin/main, no deployed_head file → NO-OP.
T="$(setup)"
if needs_deploy "$T" "" "A" "A"; then
    bad "HEAD==remote, no deployed_head file → should NO-OP"
else
    ok "HEAD==remote, no deployed_head file → NO-OP"
fi

# 12. HEAD == origin/main but deployed_head differs → UPDATE (manual pull).
#    This is the core bug: manual git pull advanced HEAD without deploying.
T="$(setup)"
if needs_deploy "$T" "A" "B" "B"; then
    ok "HEAD==remote, deployed_head differs → deploys (manual pull detected)"
else
    bad "HEAD==remote, deployed_head differs → should deploy"
fi

# 13. HEAD == origin/main and deployed_head == HEAD → NO-OP (already deployed).
T="$(setup)"
if needs_deploy "$T" "A" "A" "A"; then
    bad "HEAD==remote, deployed_head matches → should NO-OP"
else
    ok "HEAD==remote, deployed_head matches → NO-OP"
fi

# 14. HEAD != origin/main → always UPDATE (normal upstream change).
T="$(setup)"
if needs_deploy "$T" "A" "A" "B"; then
    ok "HEAD!=remote → deploys"
else
    bad "HEAD!=remote → should deploy"
fi

# 15. HEAD == origin/main == B, deployed == B → NO-OP (fully up to date).
T="$(setup)"
if needs_deploy "$T" "B" "B" "B"; then
    bad "HEAD==remote==deployed → should NO-OP"
else
    ok "HEAD==remote==deployed → NO-OP"
fi

# ── Tests for issue #66: RESTORE must NOT trigger on ff-only failure ─────────
#
# When git merge --ff-only fails (e.g. source clone has diverged from
# origin/main), the live $DEPLOY_DIR has not been modified yet — the
# snapshot was taken but rsync has not run. Calling restore_snapshot is
# unnecessary and potentially harmful.

echo ""
echo "── issue #66: no RESTORE on ff-only failure ──"

# Helper: create a repo where merge --ff-only will fail.
# local HEAD = sha_b (commit B, which is A→B)
# origin/main = sha_a (commit A)
# Since B's parent is A, a simple fast-forward won't work because local is
# AHEAD of origin — merge --ff-only would succeed here. We need true
# divergence: local must have a commit NOT reachable from origin AND origin
# must have advanced beyond the local's ancestor.
#
# Strategy: make origin/main = sha_b (commit B), then add a LOCAL-only commit
# on top, and also advance origin/main to a THIRD commit. That way:
#   local:  A → B → D   (D is local-only)
#   origin: A → B → C   (C is origin-only)
# merge --ff-only will fail because D is not an ancestor of C.
setup_diverged_repo() {
    local tmp="$1"
    local shas sha_a sha_b
    shas=$(setup_two_commits "$tmp")
    read -r sha_a sha_b <<< "$shas"

    # Both local and origin are at B. Add a local-only commit D.
    echo "local_diverge" > "$tmp/src/local_diverge"
    git -C "$tmp/src" add local_diverge
    git -C "$tmp/src" commit -q -m "local diverge D"
    local sha_d
    sha_d=$(git -C "$tmp/src" rev-parse HEAD)

    # Advance origin/main to a new commit C (not D).
    git -C "$tmp/src" checkout -q -b temp "$sha_b" 2>/dev/null
    echo "origin_adv" > "$tmp/src/origin_adv"
    git -C "$tmp/src" add origin_adv
    git -C "$tmp/src" commit -q -m "origin advance C"
    git -C "$tmp/src/.origin" fetch . temp:refs/heads/main 2>/dev/null
    git -C "$tmp/src" checkout -q main 2>/dev/null

    # Verify divergence: merge --ff-only should fail.
    if git -C "$tmp/src" merge --ff-only origin/main 2>/dev/null; then
        echo "ERROR: setup_diverged_repo did not create divergence" >&2
        return 1
    fi
    return 0
}

# 16. ff-only failure must NOT log RESTORE.
T="$(setup)"
mkdir -p "$T/deploy"
echo "original" > "$T/deploy/marker.txt"

setup_diverged_repo "$T" || {
    bad "could not set up diverged repo for test 16"
}

log_output=$(
    (
        set -euo pipefail
        export DRY_RUN=0
        export DB_PATH="$T/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$T/watchdog"
        export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$T/watchdog/self-update.last"
        export SELF_UPDATE_DEPLOYED_HEAD_FILE="$T/watchdog/self-update.deployed-head"
        export SELF_UPDATE_LOCK_FILE="$T/watchdog/self-update.lock"
        export SELF_UPDATE_SRC_REPO="$T/src"
        export SELF_UPDATE_DEPLOY_DIR="$T/deploy"
        export SELF_UPDATE_ANTIFLAP_SEC=0
        export SELF_UPDATE_SNAPSHOT_KEEP=0
        export SELF_UPDATE_ALERT_REPO="telleroutlook/claude-bot"
        unset GH_TOKEN
        # shellcheck source=/dev/null
        source "$SCRIPT"
        main
    ) 2>&1 || true
)

if echo "$log_output" | grep -q "RESTORE"; then
    bad "ff-only failure must NOT trigger RESTORE"
else
    ok "ff-only failure does NOT trigger RESTORE"
fi

# 17. After ff-only failure, the deploy directory marker must still be intact.
if [ -f "$T/deploy/marker.txt" ] && [ "$(cat "$T/deploy/marker.txt")" = "original" ]; then
    ok "deploy dir untouched after ff-only failure"
else
    bad "deploy dir was modified despite ff-only failure"
fi

# ── Tests for issue #67: staleness fallback when all gates block ────────────
#
# When the deploy gate blocks every cycle for longer than STALL_FORCE_SEC,
# the script must bypass "soft" gates (provider status, low-priority pending
# jobs, anti-flap) while still respecting the "hard" safety gates (running
# jobs, active self-edit locks).

echo ""
echo "── issue #67: staleness fallback when all gates block ──"

# Helper: run check_gate_force against a temp dir. Returns 0 (deploy) or 1 (skip).
force_gate_status() {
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
        if check_gate_force; then exit 0; else exit 1; fi
    )
}

assert_force_deploy()  { if force_gate_status "$1"; then ok "$2"; else bad "$2 (expected FORCE DEPLOY, got SKIP)"; fi; }
assert_force_skip()    { if force_gate_status "$1"; then bad "$2 (expected FORCE SKIP, got DEPLOY)"; else ok "$2"; fi; }

# Helper: run stall tracking helpers in a subshell with paths redirected.
run_record_skip() {
    local tmp="$1"
    (
        set -euo pipefail
        export DB_PATH="$tmp/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$tmp/watchdog"
        export SELF_UPDATE_LOG_FILE="$tmp/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$tmp/watchdog/self-update.last"
        export SELF_UPDATE_LOCK_FILE="$tmp/watchdog/self-update.lock"
        export SELF_UPDATE_STALL_FILE="$tmp/watchdog/self-update.stall"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        record_gate_skip
    )
}

run_clear_skip() {
    local tmp="$1"
    (
        set -euo pipefail
        export DB_PATH="$tmp/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$tmp/watchdog"
        export SELF_UPDATE_LOG_FILE="$tmp/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$tmp/watchdog/self-update.last"
        export SELF_UPDATE_LOCK_FILE="$tmp/watchdog/self-update.lock"
        export SELF_UPDATE_STALL_FILE="$tmp/watchdog/self-update.stall"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        clear_gate_skip
    )
}

run_stall_duration() {
    local tmp="$1"
    (
        set -euo pipefail
        export DB_PATH="$tmp/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$tmp/watchdog"
        export SELF_UPDATE_LOG_FILE="$tmp/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$tmp/watchdog/self-update.last"
        export SELF_UPDATE_LOCK_FILE="$tmp/watchdog/self-update.lock"
        export SELF_UPDATE_STALL_FILE="$tmp/watchdog/self-update.stall"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        stall_duration
    )
}

# 18. record_gate_skip creates the stall file; stall_duration returns >0.
T="$(setup)"
if [ -f "$T/watchdog/self-update.stall" ]; then
    bad "stall file should not exist before record_gate_skip"
else
    ok "stall file absent before record_gate_skip"
fi
run_record_skip "$T"
if [ -f "$T/watchdog/self-update.stall" ]; then
    ok "stall file created by record_gate_skip"
else
    bad "stall file should exist after record_gate_skip"
fi
dur=$(run_stall_duration "$T")
if [ "$dur" -ge 0 ] && [ "$dur" -lt 5 ]; then
    ok "stall_duration ~0 seconds after just recording ($dur s)"
else
    bad "stall_duration should be ~0 after just recording, got $dur"
fi

# 19. Calling record_gate_skip again does NOT overwrite the stall timestamp.
T="$(setup)"
run_record_skip "$T"
first_ts=$(cat "$T/watchdog/self-update.stall")
sleep 1
run_record_skip "$T"
second_ts=$(cat "$T/watchdog/self-update.stall")
if [ "$first_ts" = "$second_ts" ]; then
    ok "record_gate_skip does not overwrite existing stall timestamp"
else
    bad "record_gate_skip overwrote stall timestamp ($first_ts → $second_ts)"
fi

# 20. clear_gate_skip removes the stall file.
T="$(setup)"
run_record_skip "$T"
run_clear_skip "$T"
if [ ! -f "$T/watchdog/self-update.stall" ]; then
    ok "clear_gate_skip removes the stall file"
else
    bad "clear_gate_skip should remove stall file"
fi

# 21. stall_duration returns 0 when no stall file exists.
T="$(setup)"
dur=$(run_stall_duration "$T")
if [ "$dur" -eq 0 ]; then
    ok "stall_duration returns 0 when no stall file"
else
    bad "stall_duration should return 0 without stall file, got $dur"
fi

# 22. Force gate: idle → deploy.
T="$(setup)"; assert_force_deploy "$T" "force gate: idle deploys"

# 23. Force gate: running job STILL blocks (hard gate).
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO jobs(state,priority) VALUES('running',100);"
assert_force_skip "$T" "force gate: running job still blocks"

# 24. Force gate: active self-edit lock STILL blocks (hard gate).
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO self_edit_locks(status) VALUES('active');"
assert_force_skip "$T" "force gate: self-edit lock still blocks"

# 25. Force gate: rate-limited provider does NOT block (soft gate bypassed).
T="$(setup)"
sqlite3 "$T/db.sqlite3" "UPDATE provider_account_state SET status='rate_limited' WHERE provider='zai-glm';"
assert_force_deploy "$T" "force gate: rate-limited provider bypassed"

# 26. Force gate: low-priority pending job does NOT block (soft gate bypassed).
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO jobs(state,priority) VALUES('pending',10);"
assert_force_deploy "$T" "force gate: low-priority pending job bypassed"

# 27. Force gate: missing DB fails closed (never deploy blind).
T="$(mktemp -d)"; mkdir -p "$T/watchdog"
assert_force_skip "$T" "force gate: missing DB fails closed"

# 28. Force gate: anti-flap does NOT block (soft gate bypassed).
T="$(setup)"
echo "$(( $(date +%s) - 60 ))" > "$T/watchdog/self-update.last"
assert_force_deploy "$T" "force gate: anti-flap bypassed"

# 29. Integration: soft gate blocks, stall not yet expired → no force deploy.
#     Simulate with needs_deploy: provider rate_limited + stall just started.
#     Must have HEAD != origin/main so the script reaches the gate check.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "UPDATE provider_account_state SET status='rate_limited' WHERE provider='zai-glm';"
log_output=$(
    (
        set -euo pipefail
        export DRY_RUN=1
        export DB_PATH="$T/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$T/watchdog"
        export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$T/watchdog/self-update.last"
        export SELF_UPDATE_DEPLOYED_HEAD_FILE="$T/watchdog/self-update.deployed-head"
        export SELF_UPDATE_LOCK_FILE="$T/watchdog/self-update.lock"
        export SELF_UPDATE_STALL_FILE="$T/watchdog/self-update.stall"
        export SELF_UPDATE_SRC_REPO="$T/src"
        export SELF_UPDATE_DEPLOY_DIR="$T/deploy"
        export SELF_UPDATE_ANTIFLAP_SEC=0
        export SELF_UPDATE_STALL_FORCE_SEC=3600
        # Create a fake git repo where HEAD != origin/main
        mkdir -p "$T/src"
        git -C "$T/src" init -q
        git -C "$T/src" commit --allow-empty -q -m "init"
        local_sha=$(git -C "$T/src" rev-parse HEAD)
        echo "file_b" > "$T/src/file_b"
        git -C "$T/src" add file_b
        git -C "$T/src" commit -q -m "commit B"
        git -C "$T/src" clone --bare . "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src" remote remove origin 2>/dev/null || true
        git -C "$T/src" remote add origin "$T/src/.origin" 2>/dev/null || true
        # Set origin/main back to first commit so HEAD != origin/main
        git -C "$T/src/.origin" update-ref refs/heads/main "$local_sha"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        main
    ) 2>&1 || true
)
if echo "$log_output" | grep -q "STALL.*will retry next cycle"; then
    ok "soft gate block with fresh stall → no force deploy, logs retry"
else
    bad "soft gate block with fresh stall should log retry, got: $(echo "$log_output" | grep STALL || echo '(no STALL log)')"
fi

# 30. Integration: soft gate blocks, stall expired → force deploy proceeds.
#     Set stall file to (now - 3700) so it exceeds STALL_FORCE_SEC=3600.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "UPDATE provider_account_state SET status='rate_limited' WHERE provider='zai-glm';"
echo "$(( $(date +%s) - 3700 ))" > "$T/watchdog/self-update.stall"
log_output=$(
    (
        set -euo pipefail
        export DRY_RUN=1
        export DB_PATH="$T/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$T/watchdog"
        export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$T/watchdog/self-update.last"
        export SELF_UPDATE_DEPLOYED_HEAD_FILE="$T/watchdog/self-update.deployed-head"
        export SELF_UPDATE_LOCK_FILE="$T/watchdog/self-update.lock"
        export SELF_UPDATE_STALL_FILE="$T/watchdog/self-update.stall"
        export SELF_UPDATE_SRC_REPO="$T/src"
        export SELF_UPDATE_DEPLOY_DIR="$T/deploy"
        export SELF_UPDATE_ANTIFLAP_SEC=0
        export SELF_UPDATE_STALL_FORCE_SEC=3600
        # Create a fake git repo where HEAD != origin/main
        mkdir -p "$T/src"
        git -C "$T/src" init -q
        git -C "$T/src" commit --allow-empty -q -m "init"
        local_sha=$(git -C "$T/src" rev-parse HEAD)
        echo "file_b" > "$T/src/file_b"
        git -C "$T/src" add file_b
        git -C "$T/src" commit -q -m "commit B"
        git -C "$T/src" clone --bare . "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src" remote remove origin 2>/dev/null || true
        git -C "$T/src" remote add origin "$T/src/.origin" 2>/dev/null || true
        # Set origin/main back to first commit so HEAD != origin/main
        git -C "$T/src/.origin" update-ref refs/heads/main "$local_sha"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        main
    ) 2>&1 || true
)
if echo "$log_output" | grep -q "STALL FORCE"; then
    ok "soft gate block with expired stall → force deploy triggered"
else
    bad "soft gate block with expired stall should trigger force deploy, got: $(echo "$log_output" | grep -i 'STALL\|FORCE\|DRY_RUN' || echo '(no matching log)')"
fi

# 31. Integration: hard gate blocks, stall expired → force deploy still blocked.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO jobs(state,priority) VALUES('running',100);"
echo "$(( $(date +%s) - 3700 ))" > "$T/watchdog/self-update.stall"
log_output=$(
    (
        set -euo pipefail
        export DRY_RUN=1
        export DB_PATH="$T/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$T/watchdog"
        export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$T/watchdog/self-update.last"
        export SELF_UPDATE_DEPLOYED_HEAD_FILE="$T/watchdog/self-update.deployed-head"
        export SELF_UPDATE_LOCK_FILE="$T/watchdog/self-update.lock"
        export SELF_UPDATE_STALL_FILE="$T/watchdog/self-update.stall"
        export SELF_UPDATE_SRC_REPO="$T/src"
        export SELF_UPDATE_DEPLOY_DIR="$T/deploy"
        export SELF_UPDATE_ANTIFLAP_SEC=0
        export SELF_UPDATE_STALL_FORCE_SEC=3600
        # Create a fake git repo where HEAD != origin/main
        mkdir -p "$T/src"
        git -C "$T/src" init -q
        git -C "$T/src" commit --allow-empty -q -m "init"
        local_sha=$(git -C "$T/src" rev-parse HEAD)
        echo "file_b" > "$T/src/file_b"
        git -C "$T/src" add file_b
        git -C "$T/src" commit -q -m "commit B"
        git -C "$T/src" clone --bare . "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src" remote remove origin 2>/dev/null || true
        git -C "$T/src" remote add origin "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src/.origin" update-ref refs/heads/main "$local_sha"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        main
    ) 2>&1 || true
)
if echo "$log_output" | grep -q "force deploy blocked by hard gates"; then
    ok "hard gate block with expired stall → force deploy still blocked"
else
    bad "hard gate block with expired stall should block force deploy, got: $(echo "$log_output" | grep -i 'STALL\|FORCE\|GATE' || echo '(no matching log)')"
fi

# 32. Gate passes normally → stall file cleared.
T="$(setup)"
run_record_skip "$T"
if [ -f "$T/watchdog/self-update.stall" ]; then
    ok "stall file exists before gate passes"
else
    bad "stall file should exist after record_gate_skip"
fi
# Run check_gate on idle DB (should pass) and then clear_gate_skip.
(
    set -euo pipefail
    export DB_PATH="$T/db.sqlite3"
    export SELF_UPDATE_LOG_DIR="$T/watchdog"
    export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
    export SELF_UPDATE_STATE_FILE="$T/watchdog/self-update.last"
    export SELF_UPDATE_LOCK_FILE="$T/watchdog/self-update.lock"
    export SELF_UPDATE_STALL_FILE="$T/watchdog/self-update.stall"
    # shellcheck source=/dev/null
    source "$SCRIPT"
    if check_gate; then clear_gate_skip; fi
) 2>/dev/null || true
if [ ! -f "$T/watchdog/self-update.stall" ]; then
    ok "stall file cleared after gate passes"
else
    bad "stall file should be cleared after gate passes"
fi

# ── Tests for issue #70: deploy_code must preserve execute permission on bin/*.sh ──
#
# rsync -a preserves the source file permissions, but git only tracks the
# executable bit and a file committed without it will be 0644 in the source
# clone.  deploy_code() must guarantee that all bin/*.sh files are executable
# in $DEPLOY_DIR after the rsync.

echo ""
echo "── issue #70: deploy_code preserves execute permission on bin/*.sh ──"

# Helper: call deploy_code with redirected paths.
run_deploy_code() {
    local tmp="$1"
    (
        set -euo pipefail
        export SELF_UPDATE_LOG_DIR="$tmp/watchdog"
        export SELF_UPDATE_LOG_FILE="$tmp/watchdog/self-update.log"
        export SELF_UPDATE_SRC_REPO="$tmp/src"
        export SELF_UPDATE_DEPLOY_DIR="$tmp/deploy"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        deploy_code
    )
}

# 33. bin/*.sh files are executable after deploy_code, even when source lacks +x.
T="$(setup)"
mkdir -p "$T/src/bin" "$T/deploy/bin"
# Create a shell script in the source WITHOUT execute permission (0644).
printf '#!/usr/bin/env bash\necho hello\n' > "$T/src/bin/test-script.sh"
chmod 644 "$T/src/bin/test-script.sh"
# Verify the source file is NOT executable before deploy.
if [ -x "$T/src/bin/test-script.sh" ]; then
    bad "test-script.sh should NOT be executable in source (setup error)"
else
    ok "test-script.sh is non-executable in source (as intended)"
fi
# Run deploy_code.
run_deploy_code "$T" 2>/dev/null || true
# After deploy, the file in $DEPLOY_DIR/bin/ MUST be executable.
if [ -x "$T/deploy/bin/test-script.sh" ]; then
    ok "bin/*.sh is executable after deploy_code despite source lacking +x"
else
    bad "bin/*.sh lost execute permission after deploy_code (#70)"
fi

# 34. Existing executable bin/*.sh files remain executable after deploy_code.
T="$(setup)"
mkdir -p "$T/src/bin" "$T/deploy/bin"
printf '#!/usr/bin/env bash\necho hello\n' > "$T/src/bin/already-exec.sh"
chmod 755 "$T/src/bin/already-exec.sh"
run_deploy_code "$T" 2>/dev/null || true
if [ -x "$T/deploy/bin/already-exec.sh" ]; then
    ok "bin/*.sh that was already executable stays executable after deploy_code"
else
    bad "bin/*.sh that was executable lost execute permission after deploy_code"
fi

# 35. Multiple bin/*.sh files all get execute permission.
T="$(setup)"
mkdir -p "$T/src/bin" "$T/deploy/bin"
for name in a.sh b.sh c.sh; do
    printf '#!/usr/bin/env bash\necho %s\n' "$name" > "$T/src/bin/$name"
    chmod 644 "$T/src/bin/$name"
done
run_deploy_code "$T" 2>/dev/null || true
all_exec=true
for name in a.sh b.sh c.sh; do
    if [ ! -x "$T/deploy/bin/$name" ]; then
        all_exec=false
        break
    fi
done
if $all_exec; then
    ok "all bin/*.sh files get execute permission after deploy_code"
else
    bad "some bin/*.sh files lost execute permission after deploy_code"
fi

# ── Tests for issue #108: urgent self-update flag ────────────────────────────
#
# When $URGENT_FLAG exists, the self-update script must bypass all "soft"
# gates (low-priority pending jobs, provider status, anti-flap cooldown)
# immediately — without waiting for the STALL_FORCE_SEC timeout.
# Hard safety gates (running jobs, active self-edit locks, DB queryable)
# are still enforced.

echo ""
echo "── issue #108: urgent self-update flag ──"

# Helper: run check_urgent_flag in a subshell with paths redirected.
run_check_urgent() {
    local tmp="$1"
    (
        set -euo pipefail
        export SELF_UPDATE_URGENT_FLAG="$tmp/watchdog/self-update.urgent"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        if check_urgent_flag; then exit 0; else exit 1; fi
    )
}

# Helper: run clear_urgent_flag in a subshell with paths redirected.
run_clear_urgent() {
    local tmp="$1"
    (
        set -euo pipefail
        export SELF_UPDATE_URGENT_FLAG="$tmp/watchdog/self-update.urgent"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        clear_urgent_flag
    )
}

# 36. check_urgent_flag returns false when flag file does not exist.
T="$(setup)"
if run_check_urgent "$T" 2>/dev/null; then
    bad "check_urgent_flag should return false when flag file absent"
else
    ok "check_urgent_flag returns false when flag file absent"
fi

# 37. check_urgent_flag returns true when flag file exists.
T="$(setup)"
touch "$T/watchdog/self-update.urgent"
if run_check_urgent "$T"; then
    ok "check_urgent_flag returns true when flag file present"
else
    bad "check_urgent_flag should return true when flag file present"
fi

# 38. clear_urgent_flag removes the flag file.
T="$(setup)"
touch "$T/watchdog/self-update.urgent"
run_clear_urgent "$T"
if [ ! -f "$T/watchdog/self-update.urgent" ]; then
    ok "clear_urgent_flag removes the flag file"
else
    bad "clear_urgent_flag should remove the flag file"
fi

# 39. Urgent flag + rate-limited provider → force deploy (soft gate bypassed).
#     The check_gate function returns SKIP for rate-limited provider,
#     but the urgent flag should cause the script to use check_gate_force
#     which bypasses soft gates. We verify via full main() in DRY_RUN.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "UPDATE provider_account_state SET status='rate_limited' WHERE provider='zai-glm';"
touch "$T/watchdog/self-update.urgent"
log_output=$(
    (
        set -euo pipefail
        export DRY_RUN=1
        export DB_PATH="$T/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$T/watchdog"
        export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$T/watchdog/self-update.last"
        export SELF_UPDATE_DEPLOYED_HEAD_FILE="$T/watchdog/self-update.deployed-head"
        export SELF_UPDATE_LOCK_FILE="$T/watchdog/self-update.lock"
        export SELF_UPDATE_STALL_FILE="$T/watchdog/self-update.stall"
        export SELF_UPDATE_URGENT_FLAG="$T/watchdog/self-update.urgent"
        export SELF_UPDATE_SRC_REPO="$T/src"
        export SELF_UPDATE_DEPLOY_DIR="$T/deploy"
        export SELF_UPDATE_ANTIFLAP_SEC=0
        # Create a fake git repo where HEAD != origin/main
        mkdir -p "$T/src"
        git -C "$T/src" init -q
        git -C "$T/src" commit --allow-empty -q -m "init"
        local_sha=$(git -C "$T/src" rev-parse HEAD)
        echo "file_b" > "$T/src/file_b"
        git -C "$T/src" add file_b
        git -C "$T/src" commit -q -m "commit B"
        git -C "$T/src" clone --bare . "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src" remote remove origin 2>/dev/null || true
        git -C "$T/src" remote add origin "$T/src/.origin" 2>/dev/null || true
        # Set origin/main back to first commit so HEAD != origin/main
        git -C "$T/src/.origin" update-ref refs/heads/main "$local_sha"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        main
    ) 2>&1 || true
)
if echo "$log_output" | grep -q "URGENT.*bypassing soft gates"; then
    ok "urgent flag causes soft gate bypass when rate-limited"
else
    bad "urgent flag should cause soft gate bypass, got: $(echo "$log_output" | grep -i 'URGENT\|GATE' || echo '(no matching log)')"
fi

# 40. Urgent flag + running job → still blocked (hard gate enforced).
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO jobs(state,priority) VALUES('running',100);"
touch "$T/watchdog/self-update.urgent"
log_output=$(
    (
        set -euo pipefail
        export DRY_RUN=1
        export DB_PATH="$T/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$T/watchdog"
        export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$T/watchdog/self-update.last"
        export SELF_UPDATE_DEPLOYED_HEAD_FILE="$T/watchdog/self-update.deployed-head"
        export SELF_UPDATE_LOCK_FILE="$T/watchdog/self-update.lock"
        export SELF_UPDATE_STALL_FILE="$T/watchdog/self-update.stall"
        export SELF_UPDATE_URGENT_FLAG="$T/watchdog/self-update.urgent"
        export SELF_UPDATE_SRC_REPO="$T/src"
        export SELF_UPDATE_DEPLOY_DIR="$T/deploy"
        export SELF_UPDATE_ANTIFLAP_SEC=0
        # Create a fake git repo where HEAD != origin/main
        mkdir -p "$T/src"
        git -C "$T/src" init -q
        git -C "$T/src" commit --allow-empty -q -m "init"
        local_sha=$(git -C "$T/src" rev-parse HEAD)
        echo "file_b" > "$T/src/file_b"
        git -C "$T/src" add file_b
        git -C "$T/src" commit -q -m "commit B"
        git -C "$T/src" clone --bare . "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src" remote remove origin 2>/dev/null || true
        git -C "$T/src" remote add origin "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src/.origin" update-ref refs/heads/main "$local_sha"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        main
    ) 2>&1 || true
)
if echo "$log_output" | grep -q "URGENT.*blocked by hard gates"; then
    ok "urgent flag still blocked by running job (hard gate)"
else
    bad "urgent flag should still be blocked by running job, got: $(echo "$log_output" | grep -i 'URGENT\|GATE\|FORCE' || echo '(no matching log)')"
fi

# 41. Urgent flag + active self-edit lock → still blocked (hard gate enforced).
T="$(setup)"
sqlite3 "$T/db.sqlite3" "INSERT INTO self_edit_locks(status) VALUES('active');"
touch "$T/watchdog/self-update.urgent"
log_output=$(
    (
        set -euo pipefail
        export DRY_RUN=1
        export DB_PATH="$T/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$T/watchdog"
        export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$T/watchdog/self-update.last"
        export SELF_UPDATE_DEPLOYED_HEAD_FILE="$T/watchdog/self-update.deployed-head"
        export SELF_UPDATE_LOCK_FILE="$T/watchdog/self-update.lock"
        export SELF_UPDATE_STALL_FILE="$T/watchdog/self-update.stall"
        export SELF_UPDATE_URGENT_FLAG="$T/watchdog/self-update.urgent"
        export SELF_UPDATE_SRC_REPO="$T/src"
        export SELF_UPDATE_DEPLOY_DIR="$T/deploy"
        export SELF_UPDATE_ANTIFLAP_SEC=0
        # Create a fake git repo where HEAD != origin/main
        mkdir -p "$T/src"
        git -C "$T/src" init -q
        git -C "$T/src" commit --allow-empty -q -m "init"
        local_sha=$(git -C "$T/src" rev-parse HEAD)
        echo "file_b" > "$T/src/file_b"
        git -C "$T/src" add file_b
        git -C "$T/src" commit -q -m "commit B"
        git -C "$T/src" clone --bare . "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src" remote remove origin 2>/dev/null || true
        git -C "$T/src" remote add origin "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src/.origin" update-ref refs/heads/main "$local_sha"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        main
    ) 2>&1 || true
)
if echo "$log_output" | grep -q "URGENT.*blocked by hard gates"; then
    ok "urgent flag still blocked by self-edit lock (hard gate)"
else
    bad "urgent flag should still be blocked by self-edit lock, got: $(echo "$log_output" | grep -i 'URGENT\|GATE\|FORCE' || echo '(no matching log)')"
fi

# 42. No urgent flag + rate-limited provider → normal stall flow (not urgent).
#     Verifies that without the urgent flag, the script goes through the
#     normal stall path rather than the urgent path.
T="$(setup)"
sqlite3 "$T/db.sqlite3" "UPDATE provider_account_state SET status='rate_limited' WHERE provider='zai-glm';"
# Do NOT create the urgent flag.
log_output=$(
    (
        set -euo pipefail
        export DRY_RUN=1
        export DB_PATH="$T/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$T/watchdog"
        export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$T/watchdog/self-update.last"
        export SELF_UPDATE_DEPLOYED_HEAD_FILE="$T/watchdog/self-update.deployed-head"
        export SELF_UPDATE_LOCK_FILE="$T/watchdog/self-update.lock"
        export SELF_UPDATE_STALL_FILE="$T/watchdog/self-update.stall"
        export SELF_UPDATE_URGENT_FLAG="$T/watchdog/self-update.urgent"
        export SELF_UPDATE_SRC_REPO="$T/src"
        export SELF_UPDATE_DEPLOY_DIR="$T/deploy"
        export SELF_UPDATE_ANTIFLAP_SEC=0
        export SELF_UPDATE_STALL_FORCE_SEC=3600
        # Create a fake git repo where HEAD != origin/main
        mkdir -p "$T/src"
        git -C "$T/src" init -q
        git -C "$T/src" commit --allow-empty -q -m "init"
        local_sha=$(git -C "$T/src" rev-parse HEAD)
        echo "file_b" > "$T/src/file_b"
        git -C "$T/src" add file_b
        git -C "$T/src" commit -q -m "commit B"
        git -C "$T/src" clone --bare . "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src" remote remove origin 2>/dev/null || true
        git -C "$T/src" remote add origin "$T/src/.origin" 2>/dev/null || true
        git -C "$T/src/.origin" update-ref refs/heads/main "$local_sha"
        # shellcheck source=/dev/null
        source "$SCRIPT"
        main
    ) 2>&1 || true
)
if echo "$log_output" | grep -q "URGENT"; then
    bad "no urgent flag present — should NOT log URGENT"
else
    ok "no urgent flag — normal stall flow (no URGENT log)"
fi

echo ""
echo "── migration checksum sync ──"

T="$(mktemp -d)"
mkdir -p "$T/watchdog" "$T/deploy/migrations"
printf 'SELECT 1;\n' > "$T/deploy/migrations/001_test.sql"
sqlite3 "$T/db.sqlite3" "
    CREATE TABLE schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        checksum TEXT NOT NULL
    );
    INSERT INTO schema_migrations(version, checksum) VALUES (1, 'old');
"
(
    set -euo pipefail
    export DB_PATH="$T/db.sqlite3"
    export SELF_UPDATE_LOG_DIR="$T/watchdog"
    export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
    export SELF_UPDATE_DEPLOY_DIR="$T/deploy"
    # shellcheck source=/dev/null
    source "$SCRIPT"
    sync_migration_checksums
) >/dev/null
expected_checksum=$(
    python3 - <<'PY'
import hashlib
print(hashlib.sha256("SELECT 1;\n".encode("utf-8")).hexdigest())
PY
)
actual_checksum=$(sqlite3 "$T/db.sqlite3" "SELECT checksum FROM schema_migrations WHERE version = 1;")
if [ "$actual_checksum" = "$expected_checksum" ]; then
    ok "sync_migration_checksums updates stale checksum"
else
    bad "sync_migration_checksums checksum mismatch: expected $expected_checksum got $actual_checksum"
fi

# ── Tests for issue #241: post-deploy smoke canary (mechanism M1) ──────────
#
# After services come back active, self-update runs a bounded behavioral canary
# (bin/smoke.py) that imports every deployed module and exercises the patrol
# layer-1 dedup path. It catches regressions py_compile cannot — e.g. a missing
# `timedelta` import silently swallowed by a broad except. On canary failure the
# deploy must roll back. These tests drive run_smoke_test() directly with a
# stubbed SMOKE_BIN so no real deploy is needed.

echo ""
echo "── issue #241: post-deploy smoke canary ──"

# Helper: run run_smoke_test against $tmp with SMOKE_BIN=$2. Echoes the
# function's exit status (0 pass / 1 fail).
run_smoke_status() {
    local tmp="$1"
    local smoke_stub="$2"
    (
        set -euo pipefail
        export SELF_UPDATE_LOG_DIR="$tmp/watchdog"
        export SELF_UPDATE_LOG_FILE="$tmp/watchdog/self-update.log"
        export SELF_UPDATE_DEPLOY_DIR="$tmp/deploy"
        export SELF_UPDATE_SMOKE_BIN="$smoke_stub"
        unset SELF_UPDATE_SMOKE_RUN_AS
        # shellcheck source=/dev/null
        source "$SCRIPT"
        if run_smoke_test; then exit 0; else exit 1; fi
    )
}

# 43. A passing canary → run_smoke_test returns 0.
T="$(setup)"; mkdir -p "$T/deploy"
printf '#!/usr/bin/env bash\nexit 0\n' > "$T/smoke-ok.sh"; chmod +x "$T/smoke-ok.sh"
if [ "$(run_smoke_status "$T" "$T/smoke-ok.sh")" = "0" ]; then
    ok "passing canary → run_smoke_test returns 0"
else
    bad "passing canary should return 0"
fi

# 44. A FAILING canary → run_smoke_test returns 1 (so main() rolls back).
T="$(setup)"; mkdir -p "$T/deploy"
printf '#!/usr/bin/env bash\necho broken >&2\nexit 1\n' > "$T/smoke-fail.sh"; chmod +x "$T/smoke-fail.sh"
if [ "$(run_smoke_status "$T" "$T/smoke-fail.sh")" = "1" ]; then
    ok "failing canary → run_smoke_test returns 1 (triggers roll-back)"
else
    bad "failing canary should return 1"
fi

# 45. No canary present → run_smoke_test skips (returns 0), does not block.
T="$(setup)"; mkdir -p "$T/deploy"
if [ "$(run_smoke_status "$T" "$T/deploy/bin/smoke.py")" = "0" ]; then
    ok "missing canary binary → run_smoke_test skips (returns 0)"
else
    bad "missing canary binary should skip and return 0"
fi

# 46. A failing canary in main() triggers RESTORE + issue filing (full wiring).
#     Drives the real main() past every gate by stubbing the deploy-step
#     functions, so the only thing that can fail is the smoke canary — proving
#     the smoke-fail branch restores and files an issue.
T="$(setup)"
mkdir -p "$T/src" "$T/deploy/bin"
printf '#!/usr/bin/env bash\nexit 1\n' > "$T/deploy/bin/smoke.py"; chmod +x "$T/deploy/bin/smoke.py"
# A real git repo where HEAD != origin/main so main() proceeds.
git -C "$T/src" init -q
git -C "$T/src" commit --allow-empty -q -m "init"
local_sha=$(git -C "$T/src" rev-parse HEAD)
echo "file_b" > "$T/src/file_b"
git -C "$T/src" add file_b
git -C "$T/src" commit -q -m "commit B"
git -C "$T/src" clone --bare . "$T/src/.origin" 2>/dev/null || true
git -C "$T/src" remote remove origin 2>/dev/null || true
git -C "$T/src" remote add origin "$T/src/.origin" 2>/dev/null || true
git -C "$T/src/.origin" update-ref refs/heads/main "$local_sha"
log_output=$(
    (
        set -euo pipefail
        export DRY_RUN=0
        export DB_PATH="$T/db.sqlite3"
        export SELF_UPDATE_LOG_DIR="$T/watchdog"
        export SELF_UPDATE_LOG_FILE="$T/watchdog/self-update.log"
        export SELF_UPDATE_STATE_FILE="$T/watchdog/self-update.last"
        export SELF_UPDATE_DEPLOYED_HEAD_FILE="$T/watchdog/self-update.deployed-head"
        export SELF_UPDATE_LOCK_FILE="$T/watchdog/self-update.lock"
        export SELF_UPDATE_SRC_REPO="$T/src"
        export SELF_UPDATE_DEPLOY_DIR="$T/deploy"
        export SELF_UPDATE_ANTIFLAP_SEC=0
        export SELF_UPDATE_SNAPSHOT_KEEP=0
        export SELF_UPDATE_RESTART_WAIT=0
        export SELF_UPDATE_SMOKE_BIN="$T/deploy/bin/smoke.py"
        unset GH_TOKEN
        # shellcheck source=/dev/null
        source "$SCRIPT"
        # Stub the heavy deploy steps so we reach the smoke canary. We are
        # verifying the smoke-fail wiring, not rsync/migrations/systemctl.
        take_snapshot()        { :; }
        deploy_code()          { :; }
        compile_check()        { return 0; }
        run_db_migrations()    { return 0; }
        sync_migration_checksums() { return 0; }
        verify_services()      { return 0; }
        restore_snapshot()     { echo "RESTORE: rolled back"; }
        systemctl()            { return 0; }
        main
    ) 2>&1 || true
)
if echo "$log_output" | grep -q "SMOKE: FAIL" \
   && echo "$log_output" | grep -q "post-deploy smoke test failed" \
   && echo "$log_output" | grep -q "RESTORE"; then
    ok "failing canary in main() triggers SMOKE FAIL → RESTORE"
else
    bad "failing canary should trigger SMOKE FAIL + RESTORE in main(), got: $(echo "$log_output" | grep -i 'SMOKE\|RESTORE\|DEPLOY FAIL' || echo '(no matching log)')"
fi

echo ""
echo "──"
echo "results: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]

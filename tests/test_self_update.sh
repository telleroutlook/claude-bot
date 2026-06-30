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

echo ""
echo "──"
echo "results: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]

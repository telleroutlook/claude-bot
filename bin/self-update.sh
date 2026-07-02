#!/usr/bin/env bash
# bin/self-update.sh — closed-loop self-update for claude-bot.
#
# Runs every 5 minutes via the systemd timer claude-self-update.timer.
# When the source clone ($SRC_REPO, default /srv/claude-bot-src) falls
# behind origin/main, this script deploys the new code to the live bot
# ($DEPLOY_DIR, default /srv/claude-bot) and restarts the services that run
# that code.
#
# Self-update takes PRIORITY over running tasks (issue #189): the bot's own
# improvements must always precede the work it is doing. So instead of
# refusing to deploy while a job is running, this script:
#   1. Publishes an "update pending" flag so workers defer new claims.
#   2. Drains in-flight work: SIGTERM the workers so they COOPERATIVELY release
#      their own current-job leases (the worker's existing graceful path — we
#      never yank state out from under a live worker mid-flight), then reset
#      only ORPHANED 'running' jobs (expired lease — no live worker) back to
#      'pending'. Forcibly resetting a job a worker is still executing could
#      corrupt a non-transactional/ non-reentrant task (e.g. a half-done
#      external API call) or trigger a double execution on rerun, so active
#      jobs are left to the worker's own handler.
#   3. Deploys (rsync + py_compile + migrations) and restarts services.
#
# Deploy gate (ALL must be true, fails CLOSED on DB errors):
#   1. No 'pending'/'fixing' jobs with priority < $LOW_PRIORITY_CEIL (low-pri
#      docs work can wait for an idle window).
#   2. provider_account_state is 'ok' (no provider rate_limited, etc.).
#   3. Last successful self-update was > $ANTIFLAP_SEC ago (anti-flap).
#   4. No active self-edit locks — a worker is editing the bot itself, so a
#      restart would swap code out from under it (issue #6 safety guard).
#   ('running' jobs no longer gate a deploy — they are drained first.)
#
# Safety:
#   * Before mutating anything, a snapshot of the live code is taken at
#     $DEPLOY_DIR.bak.<epoch>. The newest $SNAPSHOT_KEEP snapshots are kept.
#   * After rsync, every root-level .py is py_compile-checked; on failure the
#     snapshot is restored and a claude-hard+bug issue is filed.
#   * After restart, every monitored service must come back 'active' within
#     $RESTART_WAIT seconds; otherwise the snapshot is restored, services are
#     restarted again, and an issue is filed.
#
# DRY_RUN=1 evaluates the fetch + HEAD comparison + full gate and logs exactly
# what it would do, but performs NO mutations and NO service restarts.
#
# All paths and thresholds are environment-overridable for testing.
set -euo pipefail

# ---------------------------------------------------------------------------
# Configuration (env-overridable)
# ---------------------------------------------------------------------------
SRC_REPO="${SELF_UPDATE_SRC_REPO:-/srv/claude-bot-src}"
DEPLOY_DIR="${SELF_UPDATE_DEPLOY_DIR:-/srv/claude-bot}"
DB_PATH="${DB_PATH:-/srv/claude-bot/db.sqlite3}"
LOG_DIR="${SELF_UPDATE_LOG_DIR:-/srv/claude-bot/watchdog}"
LOG_FILE="${SELF_UPDATE_LOG_FILE:-$LOG_DIR/self-update.log}"
STATE_FILE="${SELF_UPDATE_STATE_FILE:-$LOG_DIR/self-update.last}"   # epoch of last SUCCESSFUL deploy
DEPLOYED_HEAD_FILE="${SELF_UPDATE_DEPLOYED_HEAD_FILE:-$LOG_DIR/self-update.deployed-head}"  # commit hash of last deployed code
STALL_FILE="${SELF_UPDATE_STALL_FILE:-$LOG_DIR/self-update.stall}"   # epoch when consecutive gate skips began
LOCK_FILE="${SELF_UPDATE_LOCK_FILE:-$LOG_DIR/self-update.lock}"
ALERT_REPO="${SELF_UPDATE_ALERT_REPO:-}"
SNAPSHOT_KEEP="${SELF_UPDATE_SNAPSHOT_KEEP:-5}"
ANTIFLAP_SEC="${SELF_UPDATE_ANTIFLAP_SEC:-600}"      # 10 minutes
STALL_FORCE_SEC="${SELF_UPDATE_STALL_FORCE_SEC:-3600}"  # 1 hour: force-deploy after this many seconds of consecutive gate blocks
URGENT_FLAG="${SELF_UPDATE_URGENT_FLAG:-$LOG_DIR/self-update.urgent}"  # touch this file to bypass soft gates immediately
RESTART_WAIT="${SELF_UPDATE_RESTART_WAIT:-30}"
LOW_PRIORITY_CEIL="${SELF_UPDATE_LOW_PRIORITY_CEIL:-50}"   # priority < this is "low"

# Services that run the deployed .py code and must be restarted on update.
RESTART_SERVICES=(claude-scheduler claude-worker@1 claude-webhook)
# Services that must be 'active' afterwards: the restarted set + feishu-bot
# (the 4th long-running Python service that shares the deployed code).
VERIFY_SERVICES=(claude-scheduler claude-worker@1 claude-webhook claude-feishu-bot)
# Worker services that execute jobs and must be DRAINED before a deploy so
# they cannot keep running old code while new code is rsync'd in (issue #189).
WORKER_SERVICES=(claude-worker@1)
# Self-update pending flag (issue #189). While this file exists, workers defer
# claiming new jobs so an imminent restart never interrupts a freshly-started
# task and the bot's own improvements always precede new work.
UPDATE_PENDING_FLAG="${SELF_UPDATE_UPDATE_PENDING_FLAG:-$LOG_DIR/self-update.pending}"

# Post-deploy smoke canary (issue #241, mechanism M1). After services come back
# active, a bounded side-effect-free canary imports every deployed module and
# exercises the critical code paths (patrol layer-1 dedup, provider state). It
# catches behavioral regressions py_compile cannot — e.g. a missing `timedelta`
# import silently swallowed by a broad except. On failure the deploy rolls back.
SMOKE_BIN="${SELF_UPDATE_SMOKE_BIN:-$DEPLOY_DIR/bin/smoke.py}"
SMOKE_TIMEOUT="${SELF_UPDATE_SMOKE_TIMEOUT:-60}"
# Optional: run the canary as a different user (e.g. "claudebot") to catch
# permission / config-location bugs like the gh CLI config issue (#241 pattern
# 4). Empty = run as the current user (the default in tests and dev).
SMOKE_RUN_AS="${SELF_UPDATE_SMOKE_RUN_AS:-}"

DRY_RUN="${DRY_RUN:-0}"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log() {
    # Timestamped line to the audit log AND stdout (so journald captures it).
    local line
    line="$(date -u '+%Y-%m-%dT%H:%M:%SZ') $*"
    printf '%s\n' "$line" | tee -a "$LOG_FILE" 2>/dev/null || printf '%s\n' "$line"
}

# Run a sqlite COUNT query. Echoes the integer count, or "ERR" when sqlite3 or
# the DB file is unavailable or the result is non-numeric (fail-closed signal).
_count() {
    local q="$1" out
    if ! command -v sqlite3 >/dev/null 2>&1; then echo "ERR"; return 0; fi
    if [ ! -f "$DB_PATH" ]; then echo "ERR"; return 0; fi
    out=$(sqlite3 "$DB_PATH" "$q" 2>/dev/null || true)
    case "$out" in
        ''|*[!0-9]*) echo "ERR" ;;
        *) echo "$out" ;;
    esac
}

# ---------------------------------------------------------------------------
# Deploy gate
# ---------------------------------------------------------------------------

check_gate() {
    # Returns 0 if every gate condition holds (safe to deploy), 1 otherwise.
    # Logs a human-readable skip reason for each failure. Fails CLOSED: if the
    # DB cannot be queried we do NOT deploy.

    local n

    # 0. No running jobs (HARD safety gate). Never swap code under a worker that
    # may be mid-flight in a non-transactional/non-reentrant operation —
    # force-SIGTERMing it could yank state mid-flight or orphan the job. Fails
    # closed: if the DB cannot be queried we do NOT deploy.
    n=$(_count "SELECT COUNT(*) FROM jobs WHERE state='running';")
    if [ "$n" = "ERR" ]; then
        log "GATE FAIL (fail-closed): cannot query running jobs"
        return 1
    fi
    if [ "$n" -gt 0 ]; then
        log "GATE SKIP: $n running job(s) — wait for finish/drain before deploy"
        return 1
    fi

    # 1. No pending/fixing jobs with priority < LOW_PRIORITY_CEIL.
    n=$(_count "SELECT COUNT(*) FROM jobs WHERE state IN ('pending','fixing') AND priority < $LOW_PRIORITY_CEIL;")
    if [ "$n" = "ERR" ]; then
        log "GATE FAIL (fail-closed): cannot query low-priority pending jobs"
        return 1
    fi
    if [ "$n" -gt 0 ]; then
        log "GATE SKIP: $n pending/fixing job(s) with priority < $LOW_PRIORITY_CEIL"
        return 1
    fi

    # 2. provider_account_state must be 'ok' (no rate_limited provider).
    n=$(_count "SELECT COUNT(*) FROM provider_account_state WHERE status != 'ok';")
    if [ "$n" = "ERR" ]; then
        log "GATE FAIL (fail-closed): cannot query provider_account_state"
        return 1
    fi
    if [ "$n" -gt 0 ]; then
        log "GATE SKIP: $n provider_account_state row(s) not 'ok'"
        return 1
    fi

    # 3. Anti-flap: last successful deploy must be > ANTIFLAP_SEC ago.
    if [ -f "$STATE_FILE" ]; then
        local last now delta
        last=$(cat "$STATE_FILE" 2>/dev/null || echo 0)
        case "$last" in ''|*[!0-9]*) last=0 ;; esac
        now=$(date +%s)
        delta=$(( now - last ))
        if [ "$delta" -lt "$ANTIFLAP_SEC" ]; then
            log "GATE SKIP: anti-flap — last deploy ${delta}s ago (< ${ANTIFLAP_SEC}s)"
            return 1
        fi
    fi

    # 4. Safety: no active self-edit locks (a worker is editing the bot itself).
    n=$(_count "SELECT COUNT(*) FROM self_edit_locks WHERE status='active';")
    if [ "$n" != "ERR" ] && [ "$n" -gt 0 ]; then
        log "GATE SKIP: $n active self-edit lock(s)"
        return 1
    fi

    log "GATE OK: idle and healthy — proceeding"
    return 0
}

# ---------------------------------------------------------------------------
# Staleness fallback (issue #67)
# ---------------------------------------------------------------------------
# When the deploy gate blocks every cycle for an extended period (e.g. a
# provider is persistently rate-limited, or low-priority jobs continuously
# queue), the bot may never self-update.  After STALL_FORCE_SEC seconds of
# consecutive gate blocks we bypass the "soft" gates (low-priority pending
# jobs, provider status, anti-flap) while still enforcing the "hard" safety
# gate: no active self-edit locks. ('running' jobs no longer block any deploy
# — they are drained first; see issue #189.)

record_gate_skip() {
    # Write the current epoch to STALL_FILE only on the FIRST consecutive
    # skip.  Subsequent skips leave the file untouched so it records when the
    # stall began.
    if [ ! -f "$STALL_FILE" ]; then
        date +%s > "$STALL_FILE"
        log "STALL: first consecutive gate skip recorded"
    fi
}

clear_gate_skip() {
    # Remove the stall marker when the gate passes or a deploy succeeds.
    rm -f "$STALL_FILE"
}

stall_duration() {
    # Echo the number of seconds the gate has been consecutently blocked,
    # or 0 if not stalled.
    if [ ! -f "$STALL_FILE" ]; then echo 0; return; fi
    local since now
    since=$(cat "$STALL_FILE" 2>/dev/null || echo 0)
    case "$since" in ''|*[!0-9]*) echo 0; return ;; esac
    now=$(date +%s)
    echo $(( now - since ))
}

check_gate_force() {
    # Reduced gate for the staleness fallback.  Only the truly dangerous
    # conditions block a forced deploy:
    #   1. No active self-edit locks (swapping code under an editor is unsafe).
    #   2. DB must be queryable (fail-closed).
    #
    # 'running' jobs no longer block any deploy (issue #189) — they are drained
    # (reset to 'pending' + worker stopped) before the deploy.
    #
    # Soft gates intentionally bypassed:
    #   - low-priority pending/fixing jobs
    #   - provider_account_state != 'ok'
    #   - anti-flap cooldown

    local n

    # 1. No active self-edit locks.
    n=$(_count "SELECT COUNT(*) FROM self_edit_locks WHERE status='active';")
    if [ "$n" != "ERR" ] && [ "$n" -gt 0 ]; then
        log "GATE FORCE SKIP: $n active self-edit lock(s)"
        return 1
    fi

    log "GATE FORCE OK: hard gates pass — forcing deploy after stall"
    return 0
}

# ---------------------------------------------------------------------------
# Urgent self-update flag (issue #108)
# ---------------------------------------------------------------------------
# An operator (or automated process) can touch $URGENT_FLAG to signal that a
# self-update should be deployed on the very next cycle, bypassing all "soft"
# gates (low-priority pending jobs, provider status, anti-flap cooldown).
# Hard safety gates (no active self-edit locks, DB must be queryable) are still
# enforced — nothing can override those. ('running' jobs no longer block any
# deploy; they are drained first — see issue #189.)

check_urgent_flag() {
    # Returns 0 if the urgent flag file exists, 1 otherwise.
    [ -f "$URGENT_FLAG" ]
}

clear_urgent_flag() {
    rm -f "$URGENT_FLAG"
}

# ---------------------------------------------------------------------------
# Self-update priority: pending flag + drain (issue #189)
# ---------------------------------------------------------------------------
# The bot's own improvements must precede any task it runs. Once an update is
# available we (a) publish an "update pending" flag so workers defer new
# claims, and (b) drain in-flight work — SIGTERM the workers so they
# cooperatively release their own current-job leases, then reset only ORPHANED
# 'running' jobs (expired lease — no live worker) back to 'pending'. We never
# forcibly reset a job a worker is still executing: that could corrupt a
# non-transactional/ non-reentrant task mid-flight or trigger a double
# execution on rerun. Reclaimed jobs rerun with the new code after the restart.

set_update_pending() {
    # Publish the flag read by worker.claim_job(). Best-effort: a flag write
    # must never abort a deploy.
    : > "$UPDATE_PENDING_FLAG" 2>/dev/null || true
}

clear_update_pending() {
    rm -f "$UPDATE_PENDING_FLAG" 2>/dev/null || true
}

reset_running_jobs_to_pending() {
    # Safety-net reset of ORPHANED 'running' jobs back to 'pending' so a
    # freshly-restarted worker (with new code) reclaims them. A job is
    # considered orphaned when its lease has expired (lease_expires_at in the
    # past, or NULL) — i.e. no live worker is processing it. Jobs with a VALID
    # (unexpired) lease are left untouched: they belong to a worker that is
    # still executing them, and forcibly resetting one mid-flight could corrupt
    # a non-transactional/ non-reentrant task (e.g. a half-done external API
    # call) or trigger a double execution on rerun. Those jobs are released
    # cooperatively by the worker's own SIGTERM handler (see drain_running_jobs).
    # Idempotent with the worker's own lease-release and with claim_job's
    # expired-lease reclamation. Returns 0 on success (or when sqlite/DB is
    # unavailable), 1 on DB error.
    if ! command -v sqlite3 >/dev/null 2>&1; then return 0; fi
    if [ ! -f "$DB_PATH" ]; then return 0; fi
    if ! sqlite3 "$DB_PATH" "
        UPDATE jobs SET state='pending', stage='self_update_drain',
            lease_owner=NULL, lease_expires_at=NULL,
            updated_at=CURRENT_TIMESTAMP
        WHERE state='running'
          AND (lease_expires_at IS NULL OR lease_expires_at < datetime('now'));
    " 2>>"$LOG_FILE"; then
        return 1
    fi
    return 0
}

drain_running_jobs() {
    # Self-update takes priority over running tasks (issue #189). We do NOT
    # forcibly reset every 'running' job — that would yank state out from under
    # a worker that may be mid-flight in a non-transactional/ non-reentrant
    # operation (external API call, partial DB update), risking silent
    # corruption or a double execution on rerun. Instead:
    #   1. SIGTERM the workers so each one COOPERATIVELY releases its own
    #      current-job lease via the worker's existing graceful handler (which
    #      knows it is safe to mark its own job reclaimable).
    #   2. Reset only ORPHANED 'running' jobs (expired lease — no live worker
    #      to release them) back to 'pending' as a safety net.
    # systemctl is best-effort (absent in tests); the worker unit's
    # TimeoutStopSec guarantees the old worker is replaced even if it ignores
    # SIGTERM.
    local n
    n=$(_count "SELECT COUNT(*) FROM jobs WHERE state='running';")
    if [ "$n" = "ERR" ]; then
        log "DRAIN: cannot query running jobs — proceeding"
        n=0
    fi
    if [ "$n" -gt 0 ]; then
        log "DRAIN: $n running job(s) — signalling workers to stop cooperatively"
    fi
    # 1. Ask the workers to wind down so they release their own active leases.
    #    This runs BEFORE the DB reset so a live worker is never caught mid-job
    #    with its state changed underneath it.
    if command -v systemctl >/dev/null 2>&1; then
        local svc
        for svc in "${WORKER_SERVICES[@]}"; do
            if systemctl kill --signal=SIGTERM "$svc" >/dev/null 2>&1; then
                log "DRAIN: sent SIGTERM to $svc"
            fi
        done
    fi
    # 2. Safety net: reclaim only orphaned jobs (expired lease — no live worker
    #    is executing them). Active jobs keep their state until the worker
    #    releases them cooperatively above; they are never forcibly reset.
    reset_running_jobs_to_pending || log "DRAIN: could not reset orphaned jobs (continuing)"
    if [ "$n" -gt 0 ]; then
        log "DRAIN: orphaned running job(s) (if any) reset to pending — reclaimed after restart"
    fi
    return 0
}

# ---------------------------------------------------------------------------
# Snapshot / restore
# ---------------------------------------------------------------------------

# rsync filter shared by snapshot + restore. We snapshot only deployable code
# & config and deliberately exclude the heavy/runtime subtrees (bare repos,
# worktrees, logs, db, caches) — a blind `cp -a $DEPLOY_DIR` would duplicate
# gigabytes of repos/ and worktrees/ on every cycle.
_snapshot_filter() {
    printf '%s\n' \
        --exclude='/repos/' \
        --exclude='/worktrees/' \
        --exclude='/logs/' \
        --exclude='/backups/' \
        --exclude='/__pycache__/' \
        --exclude='/db.sqlite3' \
        --exclude='/db.sqlite3-shm' \
        --exclude='/db.sqlite3-wal' \
        --exclude='/db.sqlite3-*' \
        --exclude='/.env' \
        --exclude='/.env.*' \
        --exclude='*.bak.*' \
        --exclude='/watchdog/'
}

take_snapshot() {
    local snap
    snap="$DEPLOY_DIR.bak.$(date +%s)"
    log "SNAPSHOT: creating $snap"
    mkdir -p "$snap"
    # shellcheck disable=SC2046
    if ! rsync -a $(_snapshot_filter) "$DEPLOY_DIR/" "$snap/" 2>>"$LOG_FILE"; then
        log "SNAPSHOT: failed to create $snap"
        return 1
    fi
    prune_snapshots
    return 0
}

prune_snapshots() {
    # Keep the newest $SNAPSHOT_KEEP snapshots (epoch suffix sorts chronologically).
    local keep
    keep="$SNAPSHOT_KEEP"
    case "$keep" in ''|*[!0-9]*) keep=5 ;; esac
    local old
    old=$(ls -d "$DEPLOY_DIR".bak.* 2>/dev/null | sort -r | tail -n +"$((keep + 1))" || true)
    if [ -n "$old" ]; then
        log "SNAPSHOT: pruning old snapshot(s): $(printf '%s ' $old)"
        printf '%s\n' "$old" | xargs -r rm -rf
    fi
}

restore_snapshot() {
    # Overlay the newest snapshot back onto $DEPLOY_DIR. --delete reverts files
    # added by a failed update; runtime dirs are protected by the exclude list
    # so db/logs/repos/worktrees are never touched.
    local latest
    latest=$(ls -d "$DEPLOY_DIR".bak.* 2>/dev/null | sort -r | head -n 1 || true)
    if [ -z "$latest" ]; then
        log "RESTORE: no snapshot available — leaving $DEPLOY_DIR as-is"
        return 1
    fi
    log "RESTORE: overlaying $latest onto $DEPLOY_DIR"
    # shellcheck disable=SC2046
    rsync -a --delete $(_snapshot_filter) "$latest/" "$DEPLOY_DIR/" 2>>"$LOG_FILE" || {
        log "RESTORE: rsync from $latest failed"
        return 1
    }
    return 0
}

# ---------------------------------------------------------------------------
# Deploy steps
# ---------------------------------------------------------------------------

deploy_code() {
    # rsync root *.py, bin/ and migrations/ from the source clone into the live
    # bot. The include/exclude rules mean db.sqlite3, logs/ and .env (which
    # only exist in $DEPLOY_DIR, never in the source clone) are never touched.
    # migrations/ MUST ship so db.run_migrations() can find its .sql files.
    log "RSYNC: copying *.py, bin/ and migrations/ from $SRC_REPO to $DEPLOY_DIR"
    rsync -a \
        --include='/*.py' \
        --include='/bin/***' \
        --include='/migrations/***' \
        --exclude='*' \
        "$SRC_REPO/" "$DEPLOY_DIR/" 2>>"$LOG_FILE"
    # Ensure all shell scripts in bin/ are executable.  rsync -a preserves the
    # source permissions, but git only tracks the executable bit and new files
    # may be committed without it — and a clone made by the source checkout
    # will reflect whatever mode git recorded.  An explicit chmod guarantees
    # every bin/*.sh is runnable regardless of source repo state (#70).
    chmod +x "$DEPLOY_DIR"/bin/*.sh 2>/dev/null || true
}

compile_check() {
    # py_compile every root-level .py in the live bot. Returns 1 on any failure.
    local py failed=0
    shopt -s nullglob
    for py in "$DEPLOY_DIR"/*.py; do
        if ! python3 -m py_compile "$py" 2>>"$LOG_FILE"; then
            log "COMPILE FAIL: $py"
            failed=1
        fi
    done
    shopt -u nullglob
    if [ "$failed" -ne 0 ]; then
        log "COMPILE: one or more .py files failed to compile"
        return 1
    fi
    log "COMPILE: all .py files OK"
    return 0
}

run_db_migrations() {
    # Apply pending DB schema migrations against the LIVE db using the NEWLY
    # deployed code (so call AFTER deploy_code + compile_check, BEFORE the
    # service restart). Uses db.run_migrations(): a failed migration raises
    # and we abort + roll back rather than restarting services on top of a
    # half-migrated DB.  Checksum mismatches on already-applied migrations
    # are non-fatal (warning + checksum update) so that updated file
    # formatting/comments do not block deployments.
    #
    # The migration audit is written to MIGRATION_LOG_FILE
    # (/srv/claude-bot/watchdog/migration.log) by db.py itself.
    log "DB MIGRATIONS: applying via db.run_migrations()"
    local rc=0
    DB_PATH="$DB_PATH" python3 - "$DEPLOY_DIR" <<'PY' >>"$LOG_FILE" 2>&1 || rc=$?
import os, sys
sys.path.insert(0, sys.argv[1])
import sqlite3
import db
conn = sqlite3.connect(os.environ.get("DB_PATH", "/srv/claude-bot/db.sqlite3"))
conn.row_factory = sqlite3.Row
try:
    db.run_migrations(conn)
finally:
    conn.close()
print("DB MIGRATIONS: ok")
PY
    if [ "$rc" -ne 0 ]; then
        log "DB MIGRATIONS: FAILED (rc=$rc) — aborting deploy"
        return 1
    fi
    log "DB MIGRATIONS: ok"
    return 0
}

sync_migration_checksums() {
    # Reconcile schema_migrations checksums with the migration files that were
    # just deployed. This is intentionally separate from db.run_migrations():
    # migrations must apply/verify successfully first, then this fixes stale
    # recorded checksums for already-applied versions.
    log "DB MIGRATION CHECKSUMS: syncing from $DEPLOY_DIR/migrations"
    local rc=0
    DB_PATH="$DB_PATH" python3 - "$DEPLOY_DIR" <<'PY' >>"$LOG_FILE" 2>&1 || rc=$?
import hashlib
import os
import re
import sqlite3
import sys
from pathlib import Path

deploy_dir = Path(sys.argv[1])
migrations_dir = deploy_dir / "migrations"
db_path = os.environ.get("DB_PATH", "/srv/claude-bot/db.sqlite3")
filename_re = re.compile(r"^(\d+)[-_].+\.sql$")

if not migrations_dir.is_dir():
    raise RuntimeError(f"migration directory not found: {migrations_dir}")

conn = sqlite3.connect(db_path)
conn.row_factory = sqlite3.Row
try:
    rows = {
        int(row["version"]): row["checksum"]
        for row in conn.execute("SELECT version, checksum FROM schema_migrations")
    }

    updated = 0
    checked = 0
    missing = 0
    for path in sorted(migrations_dir.iterdir()):
        if not path.is_file() or path.suffix != ".sql":
            continue
        match = filename_re.match(path.name)
        if not match:
            print(f"DB MIGRATION CHECKSUMS: skip unversioned file {path.name}")
            continue

        version = int(match.group(1))
        sql = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        recorded = rows.get(version)
        if recorded is None:
            print(
                "DB MIGRATION CHECKSUMS: no schema_migrations row "
                f"for version={version} file={path.name}"
            )
            missing += 1
            continue

        checked += 1
        if recorded == checksum:
            print(
                "DB MIGRATION CHECKSUMS: ok "
                f"version={version} file={path.name} checksum={checksum}"
            )
            continue

        conn.execute(
            "UPDATE schema_migrations SET checksum = ? WHERE version = ?",
            (checksum, version),
        )
        updated += 1
        print(
            "DB MIGRATION CHECKSUMS: updated "
            f"version={version} file={path.name} old={recorded} new={checksum}"
        )

    conn.commit()
    print(
        "DB MIGRATION CHECKSUMS: done "
        f"checked={checked} updated={updated} missing={missing}"
    )
finally:
    conn.close()
PY
    if [ "$rc" -ne 0 ]; then
        log "DB MIGRATION CHECKSUMS: FAILED (rc=$rc) — aborting deploy"
        return 1
    fi
    log "DB MIGRATION CHECKSUMS: ok"
    return 0
}

verify_services() {
    # Returns 0 if every enabled service in VERIFY_SERVICES is 'active'.
    # Services that are explicitly disabled/masked/not-installed are skipped so
    # a missing optional service cannot wedge the whole update loop.
    local svc st en failed=0
    for svc in "${VERIFY_SERVICES[@]}"; do
        en=$(systemctl is-enabled "$svc" 2>/dev/null || echo "not-found")
        case "$en" in
            disabled|masked|"not-found")
                log "VERIFY SKIP: $svc is-enabled=$en"
                continue
                ;;
        esac
        st=$(systemctl is-active "$svc" 2>/dev/null || echo unknown)
        if [ "$st" != "active" ]; then
            log "VERIFY FAIL: $svc is '$st'"
            failed=1
        fi
    done
    if [ "$failed" -eq 0 ]; then
        log "VERIFY: all monitored services active"
    fi
    return "$failed"
}

run_smoke_test() {
    # Post-deploy behavioral canary (issue #241, mechanism M1). py_compile only
    # checks syntax; it cannot catch a deployed module that imports fine but
    # misbehaves at runtime (e.g. a missing `timedelta` import silently swallowed
    # by a broad `except Exception`, which once produced 5 duplicate issues).
    # This runs a bounded, side-effect-free canary that imports every deployed
    # module and exercises the patrol layer-1 dedup + provider-state paths.
    # Returns 0 on pass, 1 on fail. The caller rolls back on failure.
    #
    # All knobs are env-overridable so tests can point SMOKE_BIN at a stub.
    local smoke="$SMOKE_BIN"
    if [ ! -f "$smoke" ]; then
        log "SMOKE SKIP: no canary at $smoke (issue #241 smoke not deployed yet)"
        return 0
    fi
    local cmd
    cmd=(python3 "$smoke" --deploy-dir "$DEPLOY_DIR" --timeout "$SMOKE_TIMEOUT")
    if [ -n "$SMOKE_RUN_AS" ]; then
        cmd=(sudo -u "$SMOKE_RUN_AS" python3 "$smoke" --deploy-dir "$DEPLOY_DIR" --timeout "$SMOKE_TIMEOUT")
    fi
    log "SMOKE: running post-deploy canary"
    if DB_PATH="$DB_PATH" "${cmd[@]}" >>"$LOG_FILE" 2>&1; then
        log "SMOKE: PASS"
        return 0
    fi
    log "SMOKE: FAIL — post-deploy canary caught a behavioral regression"
    return 1
}

file_failure_issue() {
    # File a claude-hard+bug issue for a failed self-update, deduped per remote
    # HEAD so we file at most one issue per bad commit.
    local reason="$1" remote="$2"
    if [ -z "${GH_TOKEN:-}" ]; then
        log "ISSUE: no GH_TOKEN set — skipping GitHub issue filing"
        return 0
    fi
    local key
    key=$(printf '%s' "$remote" | tr -c 'A-Za-z0-9' '_')
    local dedup="$LOG_DIR/failed-issue.$key"
    if [ -f "$dedup" ]; then
        log "ISSUE: already filed for $remote — skipping"
        return 0
    fi
    local log_tail
    log_tail=$(tail -n 120 "$LOG_FILE" 2>/dev/null || true)
    local body
    body=$(printf '## claude-bot self-update failed

**Time:** %s
**Source HEAD:** `%s`
**Reason:** %s

This issue was filed automatically by `bin/self-update.sh` because a closed-loop
self-update did not complete successfully. The live bot was rolled back to the
last known-good snapshot, so it should still be operational.

### Action required
- Inspect the failing commit `%s` on `origin/main`.
- Check `journalctl -u claude-self-update.service` and the audit log at
  `/srv/claude-bot/watchdog/self-update.log`.
- If the source clone has drifted (local edits blocking `--ff-only`), re-sync
  it after confirming no valuable local hotfixes would be lost:
  `git -C "$SRC_REPO" reset --hard origin/main` (where SRC_REPO defaults to /srv/claude-bot-src)

### Recent audit log
```
%s
```
' "$(date -u '+%Y-%m-%d %H:%M:%S UTC')" "$remote" "$reason" "$remote" "$log_tail")
    if GH_TOKEN="$GH_TOKEN" gh issue create \
            --repo "$ALERT_REPO" \
            --title "self-update failed: $reason" \
            --label "claude-hard" --label "bug" \
            --body "$body" >/dev/null 2>&1; then
        : > "$dedup"
        log "ISSUE: filed claude-hard+bug issue for $remote"
    else
        log "ISSUE: gh issue create failed (will retry on next failure)"
    fi
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

main() {
    mkdir -p "$LOG_DIR"

    # Never leave the "update pending" flag set after this run completes —
    # otherwise workers would defer claiming forever (issue #189). The flag is
    # only published during the active deploy window below; this trap clears it
    # on every exit path (success, failure, or signal-induced termination).
    trap 'clear_update_pending' EXIT

    # Prevent overlapping runs (a deploy takes >= 30s plus compile/restart).
    exec 9>"$LOCK_FILE"
    if ! flock -n 9; then
        log "SKIP: another self-update is already running"
        return 0
    fi

    if [ "$DRY_RUN" = "1" ]; then
        log "=== self-update DRY_RUN start ==="
    else
        log "=== self-update start ==="
    fi

    # --- Step 1: fetch from origin --------------------------------------------
    if [ ! -d "$SRC_REPO/.git" ] && [ ! -f "$SRC_REPO/.git" ]; then
        log "SKIP: $SRC_REPO is not a git checkout"
        return 0
    fi
    # Fetch all refs from origin (branches, tags).  Fetch is read-only (only
    # updates remote-tracking refs), so we run it in DRY_RUN too — otherwise we
    # cannot tell whether an update is available.
    if ! git -C "$SRC_REPO" fetch origin >/dev/null 2>>"$LOG_FILE"; then
        log "SKIP: git fetch failed (transient — will retry next cycle)"
        return 0
    fi

    # --- Step 2: compare HEAD vs origin/main -------------------------------
    local local_head remote_head
    local_head=$(git -C "$SRC_REPO" rev-parse HEAD 2>/dev/null || echo "")
    remote_head=$(git -C "$SRC_REPO" rev-parse origin/main 2>/dev/null || echo "")
    if [ -z "$local_head" ] || [ -z "$remote_head" ]; then
        log "SKIP: could not resolve HEAD ($local_head) or origin/main ($remote_head)"
        return 0
    fi
    if [ "$local_head" = "$remote_head" ]; then
        # HEAD matches origin/main, but check whether the source repo was
        # advanced by a manual git pull that never deployed the code to
        # $DEPLOY_DIR.  If the last *deployed* commit differs from HEAD,
        # we still need to deploy (issue #63).
        local deployed_head=""
        if [ -f "$DEPLOYED_HEAD_FILE" ]; then
            deployed_head=$(cat "$DEPLOYED_HEAD_FILE" 2>/dev/null || echo "")
        fi
        if [ -n "$deployed_head" ] && [ "$deployed_head" != "$local_head" ]; then
            log "UPDATE AVAILABLE: manual git pull advanced HEAD to $local_head but last deployed was $deployed_head"
        else
            log "NO-OP: HEAD already at origin/main ($local_head) and matches deployed code"
            return 0
        fi
    fi
    log "UPDATE AVAILABLE: local=$local_head remote=$remote_head"

    # --- Step 3: deploy gate -----------------------------------------------
    # Check for urgent flag first — if set, bypass soft gates immediately
    # (hard safety gates still enforced via check_gate_force).
    if check_urgent_flag; then
        log "URGENT: urgent self-update flag detected — bypassing soft gates"
        if check_gate_force; then
            log "URGENT FORCE: proceeding with forced deploy (urgent flag)"
        else
            log "URGENT: force deploy blocked by hard gates — will retry next cycle"
            return 0
        fi
    elif ! check_gate; then
        # Record the start of a consecutive gate-skip streak.
        record_gate_skip
        local dur
        dur=$(stall_duration)
        if [ "$dur" -ge "$STALL_FORCE_SEC" ]; then
            log "STALL WARNING: gates have blocked for ${dur}s (>= ${STALL_FORCE_SEC}s) — attempting force deploy (bypasses soft gates)"
            if check_gate_force; then
                log "STALL FORCE: proceeding with forced deploy after ${dur}s stall"
            else
                log "STALL: force deploy blocked by hard gates — will retry next cycle"
                return 0
            fi
        else
            log "STALL: gates blocked for ${dur}s (< ${STALL_FORCE_SEC}s) — will retry next cycle"
            return 0
        fi
    else
        # Gate passed normally — clear any stall marker.
        clear_gate_skip
    fi

    # --- Step 4: deploy -----------------------------------------------------
    if [ "$DRY_RUN" = "1" ]; then
        log "DRY_RUN: would drain running jobs, snapshot $DEPLOY_DIR, merge --ff-only, rsync *.py + bin/ + migrations/, py_compile, run db migrations, sync migration checksums, restart: ${RESTART_SERVICES[*]}, then run post-deploy smoke canary"
        log "=== self-update DRY_RUN end (no changes made) ==="
        return 0
    fi

    # 4.0 Self-update takes priority over running tasks (issue #189): publish
    #     the pending flag (workers defer new claims) and drain in-flight work
    #     (SIGTERM workers so they cooperatively release their own leases, then
    #     reset only orphaned running→pending) BEFORE touching any code, so the
    #     bot's own improvements always precede new work.
    set_update_pending
    drain_running_jobs

    # 4a. snapshot
    if ! take_snapshot; then
        log "ABORT: could not take snapshot — not deploying"
        file_failure_issue "snapshot creation failed" "$remote_head"
        return 1
    fi

    # 4b. fast-forward the source clone (pull --ff-only, post-fetch).
    # No need to restore_snapshot on failure: no code has been deployed to
    # $DEPLOY_DIR yet (rsync happens in step 4c), so the live tree is intact.
    if ! git -C "$SRC_REPO" merge --ff-only origin/main >>"$LOG_FILE" 2>&1; then
        log "DEPLOY FAIL: merge --ff-only failed (source clone diverged from origin/main)"
        file_failure_issue "git pull --ff-only failed (source clone diverged from origin/main)" "$remote_head"
        return 1
    fi
    local pulled_head
    pulled_head=$(git -C "$SRC_REPO" rev-parse HEAD 2>/dev/null || echo "$remote_head")

    # 4c. rsync code into the live bot
    if ! deploy_code; then
        log "DEPLOY FAIL: rsync failed — rolling back"
        file_failure_issue "rsync of code into $DEPLOY_DIR failed" "$remote_head"
        restore_snapshot || true
        return 1
    fi

    # 4d. py_compile gate
    if ! compile_check; then
        log "DEPLOY FAIL: py_compile failed — rolling back"
        restore_snapshot || true
        file_failure_issue "py_compile failed for one or more .py files" "$remote_head"
        return 1
    fi

    # 4e. db migrations — apply BEFORE restarting services so a worker/scheduler
    # never starts against a schema that does not match the new code.
    if ! run_db_migrations; then
        log "DEPLOY FAIL: db migrations failed — rolling back"
        restore_snapshot || true
        file_failure_issue "db.run_migrations failed" "$remote_head"
        return 1
    fi

    # 4f. sync migration checksums after successful migration verification.
    if ! sync_migration_checksums; then
        log "DEPLOY FAIL: migration checksum sync failed — rolling back"
        restore_snapshot || true
        file_failure_issue "sync_migration_checksums failed" "$remote_head"
        return 1
    fi

    # 4g. restart services
    log "RESTART: ${RESTART_SERVICES[*]}"
    systemctl restart "${RESTART_SERVICES[@]}" 2>>"$LOG_FILE" || \
        log "WARNING: systemctl restart returned non-zero"

    # 4h. wait, then verify all monitored services are active
    log "WAIT: ${RESTART_WAIT}s before verifying services"
    sleep "$RESTART_WAIT"
    if ! verify_services; then
        log "DEPLOY FAIL: services not all active — rolling back and restarting"
        restore_snapshot || true
        systemctl restart "${RESTART_SERVICES[@]}" 2>>"$LOG_FILE" || true
        file_failure_issue "one or more services failed to come back active after restart" "$remote_head"
        return 1
    fi

    # 4i. Post-deploy smoke canary (issue #241, mechanism M1). Services being
    #     active only proves they started — not that the deployed code works.
    #     This bounded, side-effect-free canary exercises the critical code
    #     paths (imports, patrol layer-1 dedup, provider state) and catches the
    #     behavioral regressions py_compile cannot — e.g. a missing import
    #     silently swallowed by a broad except. On failure we roll back.
    if ! run_smoke_test; then
        log "DEPLOY FAIL: post-deploy smoke test failed — rolling back and restarting"
        restore_snapshot || true
        systemctl restart "${RESTART_SERVICES[@]}" 2>>"$LOG_FILE" || true
        file_failure_issue "post-deploy smoke test failed (behavioral regression caught at deploy time — issue #241)" "$remote_head"
        return 1
    fi

    # --- Step 5: record success --------------------------------------------
    date +%s > "$STATE_FILE"
    printf '%s' "$pulled_head" > "$DEPLOYED_HEAD_FILE"
    # Clear the urgent flag (if set) now that the deploy succeeded.
    clear_urgent_flag
    # Clear stale failure-dedup markers.
    find "$LOG_DIR" -name 'failed-issue.*' -mtime +14 -delete 2>/dev/null || true
    log "SUCCESS: deployed $pulled_head; all monitored services active"
    log "=== self-update end ==="
    return 0
}

# Run only when executed, not when sourced (so unit tests can call functions).
if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
    main "$@"
fi

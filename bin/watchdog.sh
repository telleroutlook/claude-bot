#!/usr/bin/env bash
# watchdog.sh — monitors claude-bot services and auto-recovers on failure.
# Runs every 5 minutes via systemd timer.
# Posts a GitHub issue if a service stays down after recovery attempts.
set -euo pipefail

SERVICES=("claude-scheduler" "claude-worker@1")
DB_PATH="${DB_PATH:-/srv/claude-bot/db.sqlite3}"
GH_TOKEN="${GH_TOKEN:-}"
ALERT_REPO="${ALERT_REPO:-telleroutlook/claude-bot}"
MAX_RESTART_ATTEMPTS=3
WATCHDOG_STATE_DIR="/srv/claude-bot/watchdog"
mkdir -p "$WATCHDOG_STATE_DIR"

alert_github() {
    local service="$1" reason="$2"
    [ -z "$GH_TOKEN" ] && return
    local state_file="$WATCHDOG_STATE_DIR/${service//\//_}.alerted"
    # Only alert once per hour
    if [ -f "$state_file" ]; then
        local age=$(( $(date +%s) - $(stat -c %Y "$state_file" 2>/dev/null || echo 0) ))
        [ "$age" -lt 3600 ] && return
    fi
    local body="## Service failure: \`$service\`

**Time:** $(date -u '+%Y-%m-%d %H:%M:%S UTC')
**Reason:** $reason

The watchdog attempted automatic recovery but the service did not come back up.

**Manual steps:**
\`\`\`bash
ssh vps-bigmen
systemctl status $service
journalctl -u $service -n 50
systemctl restart $service
\`\`\`"
    GH_TOKEN="$GH_TOKEN" gh issue create \
        --repo "$ALERT_REPO" \
        --title "watchdog: $service is down" \
        --label "bug" \
        --body "$body" 2>/dev/null || true
    touch "$state_file"
    echo "$(date -u) ALERT posted for $service" >> "$WATCHDOG_STATE_DIR/watchdog.log"
}

resolve_github_alert() {
    local service="$1"
    local state_file="$WATCHDOG_STATE_DIR/${service//\//_}.alerted"
    [ -f "$state_file" ] && rm -f "$state_file" || true
}

# ---------------------------------------------------------------------------
# Self-edit safety guard (issue #6).
# A job that edits telleroutlook/claude-bot itself claims a row in the
# self_edit_locks table (status='active') via worker.py. While any such lock
# is active we must NOT restart services (the running worker may be executing
# code that is being changed). Stale locks (held > SELF_EDIT_STALE_MINUTES,
# default 30) are force-released here as a safety net.
# ---------------------------------------------------------------------------
SELF_EDIT_LOG_FILE="${SELF_EDIT_LOG:-$WATCHDOG_STATE_DIR/self-edit.log}"
SELF_EDIT_STALE_MINUTES="${SELF_EDIT_STALE_MINUTES:-30}"
# Validate: must be a positive integer, else fall back to the default.
case "$SELF_EDIT_STALE_MINUTES" in
    *[!0-9]*|'') SELF_EDIT_STALE_MINUTES=30 ;;
esac

self_edit_active() {
    # Returns 0 (true) if any self-edit lock is currently active.
    [ -f "$DB_PATH" ] || return 1
    local n
    n=$(sqlite3 "$DB_PATH" \
        "SELECT COUNT(*) FROM self_edit_locks WHERE status='active';" \
        2>/dev/null || echo 0)
    [ "${n:-0}" -gt 0 ]
}

release_stale_self_edit() {
    # Force-release active self-edit locks held longer than the stale threshold
    # and append an audit entry to self-edit.log for each.
    [ -f "$DB_PATH" ] || return 0
    local stale_ids
    stale_ids=$(sqlite3 "$DB_PATH" \
        "SELECT job_id FROM self_edit_locks
         WHERE status='active'
           AND engaged_at < datetime('now','-${SELF_EDIT_STALE_MINUTES} minutes');" \
        2>/dev/null || echo "")
    [ -z "$stale_ids" ] && return 0

    mkdir -p "$WATCHDOG_STATE_DIR"
    local ts jid affected
    while IFS= read -r jid; do
        [ -z "$jid" ] && continue
        # Re-check engaged_at in the UPDATE so that a heartbeat that
        # refreshed the lock between SELECT and UPDATE is not incorrectly
        # force-released (atomic stale guard).
        affected=$(sqlite3 "$DB_PATH" \
            "UPDATE self_edit_locks
             SET status='force_released', released_at=CURRENT_TIMESTAMP
             WHERE job_id=$jid AND status='active'
               AND engaged_at < datetime('now','-${SELF_EDIT_STALE_MINUTES} minutes');
            SELECT changes();" \
            2>/dev/null || echo 0)
        if [ "${affected:-0}" -eq 0 ]; then
            continue  # heartbeat refreshed engaged_at — skip
        fi
        ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
        printf '{"ts":"%s","event":"force_release","job_id":%s,"reason":"stale: held > %s min"}\n' \
            "$ts" "$jid" "$SELF_EDIT_STALE_MINUTES" >> "$SELF_EDIT_LOG_FILE"
        echo "$(date -u) Force-released stale self-edit lock for job $jid (held > ${SELF_EDIT_STALE_MINUTES} min)" \
            >> "$WATCHDOG_STATE_DIR/watchdog.log"
    done <<< "$stale_ids"
}

check_db_health() {
    # Detect stuck running jobs (lease expired but still running in DB)
    local stuck
    stuck=$(sqlite3 "$DB_PATH" \
        "SELECT COUNT(*) FROM jobs WHERE state='running' AND lease_expires_at < datetime('now','-10 minutes');" \
        2>/dev/null || echo 0)
    if [ "$stuck" -gt 0 ]; then
        echo "$(date -u) WARNING: $stuck stuck job(s) with expired leases" >> "$WATCHDOG_STATE_DIR/watchdog.log"
        sqlite3 "$DB_PATH" \
            "UPDATE jobs SET state='pending', stage='watchdog_recovered',
             lease_owner=NULL, lease_expires_at=NULL, updated_at=CURRENT_TIMESTAMP
             WHERE state='running' AND lease_expires_at < datetime('now','-10 minutes');" \
            2>/dev/null || true
        echo "$(date -u) Recovered $stuck stuck job(s)" >> "$WATCHDOG_STATE_DIR/watchdog.log"
    fi

    # Detect orphaned running jobs: job is 'running' but worker process is gone
    # This catches the SIGTERM-mid-job scenario where lease hasn't expired yet
    local running_jobs
    running_jobs=$(sqlite3 "$DB_PATH" \
        "SELECT COUNT(*) FROM jobs WHERE state='running';" \
        2>/dev/null || echo 0)
    if [ "$running_jobs" -gt 0 ]; then
        local worker_alive=0
        if pgrep -f "worker\.py" > /dev/null 2>&1; then
            worker_alive=1
        fi
        if [ "$worker_alive" -eq 0 ]; then
            echo "$(date -u) WARNING: $running_jobs running job(s) but no worker process — releasing leases" \
                >> "$WATCHDOG_STATE_DIR/watchdog.log"
            sqlite3 "$DB_PATH" \
                "UPDATE jobs SET state='pending', stage='orphan_recovered',
                 lease_owner=NULL, lease_expires_at=NULL, updated_at=CURRENT_TIMESTAMP
                 WHERE state='running';" \
                2>/dev/null || true
            echo "$(date -u) Released $running_jobs orphaned job(s)" >> "$WATCHDOG_STATE_DIR/watchdog.log"
        fi
    fi
}

# Self-edit safety net (issue #6): force-release stale self-edit locks BEFORE
# checking services — a crashed worker must not pin the bot in self-edit mode
# and suppress service restarts for an entire cycle.
release_stale_self_edit

for service in "${SERVICES[@]}"; do
    state=$(systemctl is-active "$service" 2>/dev/null || echo "unknown")
    if [ "$state" = "active" ]; then
        resolve_github_alert "$service"
        continue
    fi

    echo "$(date -u) WARNING: $service is $state — attempting restart" >> "$WATCHDOG_STATE_DIR/watchdog.log"

    # Self-edit guard (issue #6): do not restart services while a job is
    # editing the bot itself — a restart would swap code under the worker.
    if self_edit_active; then
        echo "$(date -u) SELF_EDIT_MODE active — suppressing restart of $service (state=$state)" \
            >> "$WATCHDOG_STATE_DIR/watchdog.log"
        continue
    fi

    restart_count_file="$WATCHDOG_STATE_DIR/${service//\//_}.restarts"
    count=0
    if [ -f "$restart_count_file" ]; then
        # Reset counter if file is older than 1 hour
        age=$(( $(date +%s) - $(stat -c %Y "$restart_count_file" 2>/dev/null || echo 0) ))
        if [ "$age" -lt 3600 ]; then
            count=$(cat "$restart_count_file" 2>/dev/null || echo 0)
        else
            count=0
        fi
    fi

    if [ "$count" -lt "$MAX_RESTART_ATTEMPTS" ]; then
        systemctl restart "$service" 2>/dev/null || true
        sleep 5
        new_state=$(systemctl is-active "$service" 2>/dev/null || echo "unknown")
        echo $((count + 1)) > "$restart_count_file"
        if [ "$new_state" = "active" ]; then
            echo "$(date -u) $service recovered after restart ($((count+1)))" >> "$WATCHDOG_STATE_DIR/watchdog.log"
            resolve_github_alert "$service"
        else
            echo "$(date -u) $service still down after restart attempt $((count+1))" >> "$WATCHDOG_STATE_DIR/watchdog.log"
        fi
    else
        echo "$(date -u) $service exceeded restart attempts — alerting" >> "$WATCHDOG_STATE_DIR/watchdog.log"
        alert_github "$service" "Service failed $MAX_RESTART_ATTEMPTS restart attempts. State: $state. Check \`journalctl -u $service -n 50\`."
    fi
done

check_queue_health() {
    # Detect queue deadlock: no jobs can run
    if ! command -v python3 &>/dev/null || [ ! -f "$DB_PATH" ]; then return; fi

    DEADLOCK_FLAG="$WATCHDOG_STATE_DIR/deadlock-$(date +%Y-%m-%d-%H).flag"
    [ -f "$DEADLOCK_FLAG" ] && return  # already handled this hour

    # Count pending jobs that are runnable (not dependency-blocked)
    RUNNABLE=$(sqlite3 "$DB_PATH" "
        SELECT COUNT(*) FROM jobs j
        WHERE j.state='pending'
          AND NOT EXISTS (
            SELECT 1 FROM jobs dep
            WHERE dep.id IN (SELECT value FROM json_each(j.depends_on_jobs))
            AND dep.state NOT IN ('merged','blocked','max_retry_exceeded','provider_blocked')
          )
    " 2>/dev/null || echo "1")

    TOTAL_PENDING=$(sqlite3 "$DB_PATH" "SELECT COUNT(*) FROM jobs WHERE state='pending';" 2>/dev/null || echo "1")

    if [ "$TOTAL_PENDING" -gt 0 ] && [ "$RUNNABLE" -eq 0 ]; then
        echo "$(date -u) DEADLOCK DETECTED: $TOTAL_PENDING pending jobs, 0 runnable" >> "$WATCHDOG_STATE_DIR/watchdog.log"

        # Auto-fix: clear all depends_on_jobs for pending jobs (break the deadlock)
        sqlite3 "$DB_PATH" "
            UPDATE jobs SET depends_on_jobs='[]', updated_at=CURRENT_TIMESTAMP
            WHERE state='pending';
        " 2>/dev/null && \
        echo "$(date -u) Auto-fixed: cleared all deps for pending jobs" >> "$WATCHDOG_STATE_DIR/watchdog.log"

        touch "$DEADLOCK_FLAG"
        # Clean old flags
        find "$WATCHDOG_STATE_DIR" -name "deadlock-*.flag" -mtime +1 -delete 2>/dev/null || true

        # Send Feishu notification
        if [ -n "$FEISHU_WEBHOOK_URL" ]; then
            python3 - <<PYEOF 2>/dev/null || true
import os, sys
sys.path.insert(0, '/srv/claude-bot')
os.environ.setdefault('FEISHU_WEBHOOK_URL', '$FEISHU_WEBHOOK_URL')
os.environ.setdefault('FEISHU_SIGN_KEY', '${FEISHU_SIGN_KEY:-}')
try:
    from notify import notify
    notify("⚠️ 开发队列死锁！\n\n${TOTAL_PENDING} 个任务全部被依赖阻塞，无法执行。\n\n已自动清除循环依赖，任务将继续执行。", feishu_title="⚠️ 队列死锁已自动修复", feishu_color="orange")
except Exception as e:
    print(e)
PYEOF
        fi
    fi
}

# DB health check
check_db_health

# Queue deadlock check
check_queue_health

# Extended watchdog (issue #7): auto-file self-fix issues for stuck jobs and
# re-queue blocked jobs once the fixing PR merges. Runs in Python for testability.
run_self_fix_watchdog() {
    if ! command -v python3 &>/dev/null; then return; fi
    if [ ! -f "/srv/claude-bot/watchdog.py" ]; then return; fi
    echo "$(date -u) self-fix watchdog cycle start" >> "$WATCHDOG_STATE_DIR/watchdog.log"
    PYTHONPATH=/srv/claude-bot DB_PATH="$DB_PATH" python3 /srv/claude-bot/watchdog.py \
        >> "$WATCHDOG_STATE_DIR/watchdog.log" 2>&1 || \
        echo "$(date -u) WARNING: self-fix watchdog exited non-zero" >> "$WATCHDOG_STATE_DIR/watchdog.log"
}
run_self_fix_watchdog

# Daily token report (only once per day)
REPORT_FLAG="$WATCHDOG_STATE_DIR/token-report-$(date +%Y-%m-%d).done"
if [ ! -f "$REPORT_FLAG" ]; then
    if command -v sqlite3 &>/dev/null && [ -f "$DB_PATH" ]; then
        TOKEN_REPORT=$(sqlite3 "$DB_PATH" "
SELECT
  'Today: merged=' || (SELECT COUNT(*) FROM jobs WHERE state='merged' AND DATE(finished_at)=DATE('now')) ||
  ' tokens_in=' || COALESCE((SELECT SUM(token_input) FROM jobs WHERE DATE(finished_at)=DATE('now')),0) ||
  ' tokens_out=' || COALESCE((SELECT SUM(token_output) FROM jobs WHERE DATE(finished_at)=DATE('now')),0) ||
  ' | Total: merged=' || (SELECT COUNT(*) FROM jobs WHERE state='merged') ||
  ' failed=' || (SELECT COUNT(*) FROM jobs WHERE state='max_retry_exceeded') ||
  ' pending=' || (SELECT COUNT(*) FROM jobs WHERE state IN ('pending','fixing'))
;" 2>/dev/null || echo "")
        if [ -n "$TOKEN_REPORT" ]; then
            echo "$(date -u) DAILY REPORT: $TOKEN_REPORT" >> "$WATCHDOG_STATE_DIR/watchdog.log"
        fi
    fi
    touch "$REPORT_FLAG"
    # Clean old report flags (keep 7 days)
    find "$WATCHDOG_STATE_DIR" -name "token-report-*.done" -mtime +7 -delete 2>/dev/null || true
fi

# Soft daily token budget check
DAILY_TOKEN_SOFT_LIMIT="${DAILY_TOKEN_SOFT_LIMIT:-300000}"
if command -v sqlite3 &>/dev/null && [ -f "$DB_PATH" ]; then
    TOKENS_TODAY=$(sqlite3 "$DB_PATH" "
        SELECT COALESCE(SUM(token_input+token_output),0) FROM jobs
        WHERE DATE(finished_at)=DATE('now');" 2>/dev/null || echo "0")
    if [ "$TOKENS_TODAY" -gt "$DAILY_TOKEN_SOFT_LIMIT" ]; then
        TOKEN_WARN_FLAG="$WATCHDOG_STATE_DIR/token-warn-$(date +%Y-%m-%d).flag"
        if [ ! -f "$TOKEN_WARN_FLAG" ]; then
            touch "$TOKEN_WARN_FLAG"
            echo "$(date -u) TOKEN WARNING: today=${TOKENS_TODAY} > limit=${DAILY_TOKEN_SOFT_LIMIT}" >> "$WATCHDOG_STATE_DIR/watchdog.log"
            if [ -n "${FEISHU_WEBHOOK_URL:-}" ]; then
                python3 - <<PYEOF 2>/dev/null || true
import os, sys
sys.path.insert(0, '/srv/claude-bot')
os.environ.setdefault('FEISHU_WEBHOOK_URL', '$FEISHU_WEBHOOK_URL')
os.environ.setdefault('FEISHU_SIGN_KEY', '${FEISHU_SIGN_KEY:-}')
try:
    from notify import notify
    notify("今日 Token 消耗 **${TOKENS_TODAY}**，超过软限制 ${DAILY_TOKEN_SOFT_LIMIT}。\n\n可通过 MAX_CONCURRENT_JOBS=1 降低并发，或检查是否有异常大的 job。", feishu_title="⚠️ 每日 Token 超限提醒", feishu_color="orange")
except Exception as e:
    print(e)
PYEOF
            fi
        fi
    fi
fi

# Daily summary Feishu notification (sent at 10 PM local time ± 30min window)
HOUR=$(date +%H)
SUMMARY_FLAG="$WATCHDOG_STATE_DIR/daily-summary-$(date +%Y-%m-%d).flag"
if [ "$HOUR" -ge 22 ] && [ ! -f "$SUMMARY_FLAG" ] && [ -f "$DB_PATH" ]; then
    touch "$SUMMARY_FLAG"
    find "$WATCHDOG_STATE_DIR" -name "daily-summary-*.flag" -mtime +7 -delete 2>/dev/null || true
    if [ -n "${FEISHU_WEBHOOK_URL:-}" ]; then
        python3 - <<PYEOF 2>/dev/null || true
import os, sys, sqlite3
sys.path.insert(0, '/srv/claude-bot')
os.environ.setdefault('FEISHU_WEBHOOK_URL', '$FEISHU_WEBHOOK_URL')
os.environ.setdefault('FEISHU_SIGN_KEY', '${FEISHU_SIGN_KEY:-}')
try:
    conn = sqlite3.connect('$DB_PATH', timeout=5)
    merged_today = conn.execute("SELECT COUNT(*) FROM jobs WHERE state='merged' AND DATE(finished_at)=DATE('now')").fetchone()[0]
    total_merged = conn.execute("SELECT COUNT(*) FROM jobs WHERE state='merged'").fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM jobs WHERE state='pending'").fetchone()[0]
    tokens_today = conn.execute("SELECT COALESCE(SUM(token_input+token_output),0) FROM jobs WHERE DATE(finished_at)=DATE('now')").fetchone()[0]
    avg_tokens = conn.execute("SELECT COALESCE(AVG(token_input+token_output),0) FROM jobs WHERE state='merged' AND token_input>0").fetchone()[0]
    avg_retries = conn.execute("SELECT COALESCE(AVG(retry_count),0) FROM jobs WHERE state='merged'").fetchone()[0]
    conn.close()
    from notify import notify
    notify(
        f"**今日进度：** 合并 {merged_today} 个 / 累计 {total_merged} 个\n"
        f"**明日队列：** {pending} 个待执行\n"
        f"**平均消耗：** {int(avg_tokens):,} tokens/任务 | 平均重试 {avg_retries:.1f} 次\n"
        f"**Token 消耗：** {tokens_today:,}",
        feishu_title="📊 每日开发汇总",
        feishu_color="blue"
    )
except Exception as e:
    print(e)
PYEOF
    fi
fi

# Append daily metrics to metrics.jsonl (Fix 7: historical metrics)
METRICS_FILE="/srv/claude-bot/metrics.jsonl"
METRICS_DATE=$(date +%Y-%m-%d)
if [ ! -f "${WATCHDOG_STATE_DIR}/metrics-${METRICS_DATE}.done" ]; then
    if command -v sqlite3 &>/dev/null && [ -f "$DB_PATH" ]; then
        METRICS=$(sqlite3 "$DB_PATH" "
SELECT json_object(
  'date', date('now'),
  'merged', (SELECT COUNT(*) FROM jobs WHERE state='merged' AND DATE(finished_at)=date('now')),
  'failed', (SELECT COUNT(*) FROM jobs WHERE state='max_retry_exceeded' AND DATE(updated_at)=date('now')),
  'pending', (SELECT COUNT(*) FROM jobs WHERE state IN ('pending','fixing')),
  'tokens_in', COALESCE((SELECT SUM(token_input) FROM jobs WHERE DATE(finished_at)=date('now')),0),
  'tokens_out', COALESCE((SELECT SUM(token_output) FROM jobs WHERE DATE(finished_at)=date('now')),0),
  'total_merged', (SELECT COUNT(*) FROM jobs WHERE state='merged')
);" 2>/dev/null || echo "")
        if [ -n "$METRICS" ]; then
            echo "$METRICS" >> "$METRICS_FILE"
            touch "${WATCHDOG_STATE_DIR}/metrics-${METRICS_DATE}.done"
            # Keep 90 days of metrics (one line per day, so truncate to 90 lines)
            if [ -f "$METRICS_FILE" ]; then
                tail -90 "$METRICS_FILE" > "${METRICS_FILE}.tmp" && mv "${METRICS_FILE}.tmp" "$METRICS_FILE"
            fi
            # Clean old done flags
            find "$WATCHDOG_STATE_DIR" -name "metrics-*.done" -mtime +7 -delete 2>/dev/null || true
        fi
    fi
fi

# Daily SQLite backup
BACKUP_DIR="/srv/claude-bot/backups"
mkdir -p "$BACKUP_DIR"
BACKUP_FILE="$BACKUP_DIR/db-$(date +%Y-%m-%d).sqlite3"
if [ ! -f "$BACKUP_FILE" ] && [ -f "$DB_PATH" ]; then
    sqlite3 "$DB_PATH" ".backup $BACKUP_FILE" 2>/dev/null && \
        echo "$(date -u) Backup: $BACKUP_FILE" >> "$WATCHDOG_STATE_DIR/watchdog.log"
    # Keep last 7 backups
    ls -t "$BACKUP_DIR"/db-*.sqlite3 2>/dev/null | tail -n +8 | xargs -r rm -f
fi

# Clean old job logs (keep 7 days)
if [ -d "/srv/claude-bot/logs/jobs" ]; then
    find /srv/claude-bot/logs/jobs -name "*.log" -mtime +7 -delete 2>/dev/null || true
fi

# Clean orphaned worktrees (older than 2 days, no running job) (Fix 8)
WORKTREE_BASE="/srv/claude-bot/worktrees"
if [ -d "$WORKTREE_BASE" ]; then
    find "$WORKTREE_BASE" -mindepth 2 -maxdepth 2 -type d -mtime +2 | while read wt; do
        issue_dir=$(basename "$wt")
        issue_num=$(echo "$issue_dir" | grep -oE '[0-9]+$' || echo "")
        if [ -n "$issue_num" ]; then
            running=$(sqlite3 "$DB_PATH" \
                "SELECT COUNT(*) FROM jobs WHERE worktree_path='$wt' AND state='running';" \
                2>/dev/null || echo "1")
            if [ "$running" -eq 0 ]; then
                echo "$(date -u) Cleaning orphaned worktree: $wt" >> "$WATCHDOG_STATE_DIR/watchdog.log"
                git worktree remove --force "$wt" 2>/dev/null || rm -rf "$wt"
            fi
        fi
    done
fi

# Rotate log (keep last 500 lines)
if [ -f "$WATCHDOG_STATE_DIR/watchdog.log" ]; then
    tail -500 "$WATCHDOG_STATE_DIR/watchdog.log" > "$WATCHDOG_STATE_DIR/watchdog.log.tmp" \
        && mv "$WATCHDOG_STATE_DIR/watchdog.log.tmp" "$WATCHDOG_STATE_DIR/watchdog.log"
fi

# Disk usage alert
DISK_PCT=$(df / | awk 'NR==2{gsub(/%/,""); print $5}')
if [ -n "$DISK_PCT" ] && [ "$DISK_PCT" -gt 80 ]; then
    echo "$(date -u) WARNING: disk usage ${DISK_PCT}%" >> "$WATCHDOG_STATE_DIR/watchdog.log"
    DISK_ALERT_FLAG="$WATCHDOG_STATE_DIR/disk-alert-$(date +%Y-%m-%d).flag"
    if [ ! -f "$DISK_ALERT_FLAG" ]; then
        touch "$DISK_ALERT_FLAG"
        if [ -n "$FEISHU_WEBHOOK_URL" ]; then
            python3 - <<PYEOF 2>/dev/null || true
import os, sys
sys.path.insert(0, '/srv/claude-bot')
os.environ.setdefault('FEISHU_WEBHOOK_URL', '$FEISHU_WEBHOOK_URL')
os.environ.setdefault('FEISHU_SIGN_KEY', '${FEISHU_SIGN_KEY:-}')
try:
    from notify import notify
    notify("磁盘使用率 **${DISK_PCT}%**，请及时清理日志或数据", feishu_title="⚠️ 磁盘空间不足", feishu_color="red")
except Exception as e:
    print(e)
PYEOF
        fi
    fi
fi
# Clean old disk alert flags (keep 3 days)
find "$WATCHDOG_STATE_DIR" -name "disk-alert-*.flag" -mtime +3 -delete 2>/dev/null || true

# Weekly VACUUM to reclaim space from deleted rows
VACUUM_FLAG="$WATCHDOG_STATE_DIR/vacuum-$(date +%Y-%W).flag"
if [ ! -f "$VACUUM_FLAG" ] && [ -f "$DB_PATH" ]; then
    sqlite3 "$DB_PATH" "VACUUM;" 2>/dev/null && \
        echo "$(date -u) DB VACUUM complete" >> "$WATCHDOG_STATE_DIR/watchdog.log"
    touch "$VACUUM_FLAG"
    # Keep only 4 weeks of flags
    find "$WATCHDOG_STATE_DIR" -name "vacuum-*.flag" -mtime +30 -delete 2>/dev/null || true
fi

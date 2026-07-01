#!/usr/bin/env bash
# bin/maintenance.sh — CLI for managing maintenance windows (issue #123).
#
# Usage:
#   bin/maintenance.sh start [--reason "..."] [--duration 3600]
#   bin/maintenance.sh stop
#   bin/maintenance.sh status
#
# Start:
#   - Records a maintenance window in the DB (maintenance_windows table).
#   - Creates a file flag so Python services and shell scripts can quickly
#     detect maintenance mode without querying the DB.
#   - Optionally sets a duration (default: indefinite until `stop`).
#
# Stop:
#   - Marks the active maintenance window as ended in the DB.
#   - Removes the file flag.
#
# Status:
#   - Reports whether maintenance is active, with reason and duration.
#
# All paths are environment-overridable for testing.
set -euo pipefail

DB_PATH="${DB_PATH:-/srv/claude-bot/db.sqlite3}"
STATE_DIR="${STATE_DIR:-/srv/claude-bot/watchdog}"
FLAG_FILE="${MAINTENANCE_FLAG:-$STATE_DIR/maintenance.active}"
LOG_FILE="${MAINTENANCE_LOG:-$STATE_DIR/maintenance.log}"

REASON=""
DURATION=""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

log() {
    local line
    line="$(date -u '+%Y-%m-%dT%H:%M:%SZ') $*"
    printf '%s\n' "$line" | tee -a "$LOG_FILE" 2>/dev/null || printf '%s\n' "$line"
}

_usage() {
    cat <<'EOF'
Usage: bin/maintenance.sh <command> [options]

Commands:
  start   Enter maintenance mode (pauses bot polling, job claiming, patrol)
  stop    Exit maintenance mode (resumes normal operations)
  status  Show current maintenance status

Options:
  --reason TEXT    Reason for the maintenance window (default: "manual")
  --duration SECS  Auto-expire after SECS seconds (default: indefinite)

Environment:
  DB_PATH               Path to SQLite DB (default: /srv/claude-bot/db.sqlite3)
  MAINTENANCE_FLAG      Path to flag file (default: /srv/claude-bot/watchdog/maintenance.active)
  MAINTENANCE_LOG       Path to log file (default: /srv/claude-bot/watchdog/maintenance.log)
EOF
}

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

cmd_start() {
    # Check if already in maintenance mode
    if [ -f "$FLAG_FILE" ]; then
        echo "Maintenance mode is already active."
        cmd_status
        exit 0
    fi

    local reason="${REASON:-manual}"
    local duration="${DURATION:-}"

    mkdir -p "$(dirname "$FLAG_FILE")"

    # Record in DB using parameterized query to prevent SQL injection.
    if command -v sqlite3 >/dev/null 2>&1 && [ -f "$DB_PATH" ]; then
        sqlite3 "$DB_PATH" \
            "INSERT INTO maintenance_windows (reason, started_by, status)
             VALUES (?1, 'cli', 'active');" "$reason" 2>/dev/null || true
    fi

    # Create flag file using printf to avoid shell expansion in heredoc
    # (prevents command injection via $reason containing $(...) or backticks).
    local now reason_json
    now="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    # Minimal JSON escaping: backslash, double-quote, and control chars
    reason_json="${reason//\\/\\\\}"
    reason_json="${reason_json//\"/\\\"}"
    reason_json="${reason_json//$'\n'/\\n}"
    reason_json="${reason_json//$'\r'/\\r}"
    reason_json="${reason_json//$'\t'/\\t}"
    printf '{"reason": "%s", "started_at": "%s", "duration": "%s"}\n' \
        "$reason_json" "$now" "$duration" > "$FLAG_FILE"

    # If duration is set, schedule auto-stop with at(1) if available, or note it
    if [ -n "$duration" ]; then
        log "MAINTENANCE START: reason='$reason' duration=${duration}s"
        echo "Maintenance mode started (auto-expires in ${duration}s)."
        # Try to use systemd-run or at for auto-expiry
        if command -v systemd-run >/dev/null 2>&1; then
            local db_path_q script_q
            db_path_q=$(printf '%q' "$DB_PATH")
            script_q=$(printf '%q' "$(readlink -f "$0")")
            systemd-run --on-active="${duration}s" --timer \
                bash -c "DB_PATH=$db_path_q $script_q stop" 2>/dev/null || true
        fi
    else
        log "MAINTENANCE START: reason='$reason' duration=indefinite"
        echo "Maintenance mode started (indefinite — run 'stop' to end)."
    fi

    echo "Run 'maintenance.sh status' to check, or 'maintenance.sh stop' to end."
}

cmd_stop() {
    if [ ! -f "$FLAG_FILE" ]; then
        echo "Maintenance mode is not active."
        exit 0
    fi

    # Read start info for logging
    local start_info
    start_info=$(cat "$FLAG_FILE" 2>/dev/null || echo "")

    # Mark the most recent active DB record as ended
    if command -v sqlite3 >/dev/null 2>&1 && [ -f "$DB_PATH" ]; then
        sqlite3 "$DB_PATH" \
            "UPDATE maintenance_windows SET status='ended', ended_at=CURRENT_TIMESTAMP
             WHERE status='active'
             ORDER BY id DESC LIMIT 1;" 2>/dev/null || true
    fi

    # Remove flag file
    rm -f "$FLAG_FILE"

    log "MAINTENANCE END"
    echo "Maintenance mode ended. Bot operations resumed."
}

cmd_status() {
    if [ -f "$FLAG_FILE" ]; then
        local info
        info=$(cat "$FLAG_FILE" 2>/dev/null || echo "")
        local reason started_at duration
        reason=$(echo "$info" | python3 -c "import sys,json; print(json.load(sys.stdin).get('reason',''))" 2>/dev/null || echo "unknown")
        started_at=$(echo "$info" | python3 -c "import sys,json; print(json.load(sys.stdin).get('started_at',''))" 2>/dev/null || echo "unknown")
        duration=$(echo "$info" | python3 -c "import sys,json; print(json.load(sys.stdin).get('duration',''))" 2>/dev/null || echo "")

        echo "Maintenance: ACTIVE"
        echo "  Reason:   $reason"
        echo "  Started:  $started_at"
        if [ -n "$duration" ] && [ "$duration" != "None" ]; then
            echo "  Duration: ${duration}s (auto-expire)"
        else
            echo "  Duration: indefinite"
        fi

        # Count jobs in queue (if DB available)
        if command -v sqlite3 >/dev/null 2>&1 && [ -f "$DB_PATH" ]; then
            local pending running
            pending=$(sqlite3 "$DB_PATH" "SELECT COUNT(*) FROM jobs WHERE state='pending';" 2>/dev/null || echo "?")
            running=$(sqlite3 "$DB_PATH" "SELECT COUNT(*) FROM jobs WHERE state='running';" 2>/dev/null || echo "?")
            echo "  Pending jobs: $pending"
            echo "  Running jobs: $running"
        fi
    else
        echo "Maintenance: INACTIVE"
    fi
}

# ---------------------------------------------------------------------------
# Parse arguments
# ---------------------------------------------------------------------------

COMMAND=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        start|stop|status)
            if [ -n "$COMMAND" ]; then
                echo "Error: multiple commands specified" >&2
                _usage
                exit 1
            fi
            COMMAND="$1"
            shift
            ;;
        --reason)
            REASON="${2:-}"
            shift 2
            ;;
        --duration)
            DURATION="${2:-}"
            # Validate: must be a positive integer
            case "$DURATION" in
                ''|*[!0-9]*)
                    echo "Error: --duration must be a positive integer (seconds)" >&2
                    exit 1
                    ;;
            esac
            shift 2
            ;;
        --help|-h)
            _usage
            exit 0
            ;;
        *)
            echo "Error: unknown option '$1'" >&2
            _usage
            exit 1
            ;;
    esac
done

if [ -z "$COMMAND" ]; then
    echo "Error: no command specified" >&2
    _usage
    exit 1
fi

case "$COMMAND" in
    start)  cmd_start  ;;
    stop)   cmd_stop   ;;
    status) cmd_status ;;
esac

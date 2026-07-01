#!/usr/bin/env bash
# deploy.sh — copy bot files to VPS and install systemd services.
#
# Usage:
#   VPS=root@141.98.198.106 ./deploy.sh              # production profile (default)
#   VPS=root@host PROFILE=staging ./deploy.sh       # staging profile
#   VPS=root@host ./deploy.sh --profile minimal      # minimal profile
#   ./deploy.sh --list-profiles                      # list available profiles
#   ./deploy.sh --validate-profile staging           # validate a profile
#
# Deployment profiles (defined in profiles.yml) control:
#   - Which systemd services are installed and enabled
#   - Number of worker instances and their resource limits
#   - Base directories and system user
#   - Whether to deploy optional components (sudoers, claude overlay, etc.)
#
# All paths and settings can be overridden via environment variables or the
# selected profile. Profile values can be overridden by explicit env vars.
set -euo pipefail

BOT_SRC="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$BOT_SRC/.." && pwd)"
PROFILE_LOADER="$BOT_SRC/bin/load-profile.py"

# ---------------------------------------------------------------------------
# Profile loading
# ---------------------------------------------------------------------------

load_profile_vars() {
    # Evaluate the Python profile loader and capture output.
    # Profile values are exported as uppercase shell variables that can be
    # overridden by existing env vars of the same name.
    local profile_output
    profile_output=$(python3 "$PROFILE_LOADER" --profile "$_PROFILE_NAME") || {
        echo "ERROR: failed to load profile '$_PROFILE_NAME' from profiles.yml"
        exit 1
    }
    # Source the profile output, but don't override variables that are already
    # set in the environment (explicit env vars take precedence over profile).
    while IFS='=' read -r key value; do
        [ -z "$key" ] && continue
        if [ -z "${!key+x}" ]; then
            export "$key=$value"
        fi
    done <<< "$profile_output"
}

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

_PROFILE_NAME=""
_VPS=""
_SSH_KEY=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --profile)
            _PROFILE_NAME="$2"
            shift 2
            ;;
        --list-profiles)
            python3 "$PROFILE_LOADER" --list
            exit 0
            ;;
        --validate-profile)
            python3 "$PROFILE_LOADER" --profile "$2" --validate
            exit $?
            ;;
        --help|-h)
            echo "Usage: VPS=user@host ./deploy.sh [OPTIONS]"
            echo ""
            echo "Options:"
            echo "  --profile NAME         Use deployment profile (default: production)"
            echo "  --list-profiles        List available deployment profiles"
            echo "  --validate-profile N   Validate a profile definition"
            echo "  --help, -h             Show this help"
            echo ""
            echo "Environment variables:"
            echo "  VPS          Target host (user@host) — required"
            echo "  SSH_KEY      SSH private key path (default: ~/.ssh/vps-greencloud-jp-bigmem.key)"
            echo "  PROFILE      Deployment profile name (default: production)"
            echo ""
            echo "Profiles defined in profiles.yml control which services, resource"
            echo "limits, and optional components are deployed."
            exit 0
            ;;
        *)
            echo "Unknown option: $1 (use --help for usage)" >&2
            exit 1
            ;;
    esac
done

# Profile name: CLI flag > env var > default
_PROFILE_NAME="${_PROFILE_NAME:-${PROFILE:-production}}"

# ---------------------------------------------------------------------------
# Load profile and resolve VPS
# ---------------------------------------------------------------------------

load_profile_vars

VPS="${VPS:?Set VPS=user@host}"
SSH_KEY="${SSH_KEY:-~/.ssh/vps-greencloud-jp-bigmem.key}"

SSH="ssh -i $SSH_KEY -o StrictHostKeyChecking=accept-new"
SCP="scp -i $SSH_KEY"

echo "==> Deploying profile '$_PROFILE_NAME' to $VPS"
echo "    deploy_base: $DEPLOY_BASE"
echo "    user: $USER"
echo "    services: $SERVICES"
echo "    workers: $WORKERS"

# ---------------------------------------------------------------------------
# Helper: check if a service name is in the profile's service list
# ---------------------------------------------------------------------------

has_service() {
    local svc="$1"
    # shellcheck disable=SC2206
    local svcs=($SERVICES)
    for s in "${svcs[@]}"; do
        if [ "$s" = "$svc" ]; then
            return 0
        fi
    done
    return 1
}

# ---------------------------------------------------------------------------
# 1. Create directories on VPS
# ---------------------------------------------------------------------------

echo "==> Creating directories on $VPS"
$SSH "$VPS" bash <<REMOTE
set -e
useradd -m -s /bin/bash $USER 2>/dev/null || true
mkdir -p $DEPLOY_BASE/{repos,worktrees,bin,logs,watchdog}
mkdir -p $ENV_DIR
chown -R $USER:$USER $DEPLOY_BASE
chmod 750 $DEPLOY_BASE
REMOTE

# ---------------------------------------------------------------------------
# 2. Copy Python scripts
# ---------------------------------------------------------------------------

echo "==> Copying Python scripts"
# shellcheck disable=SC2206
PY_SCRIPTS=($PYTHON_SCRIPTS)
for py in "${PY_SCRIPTS[@]}"; do
    if [ -f "$BOT_SRC/$py" ]; then
        $SCP "$BOT_SRC/$py" "$VPS:$DEPLOY_BASE/$py"
    fi
done

# ---------------------------------------------------------------------------
# 3. Copy shell scripts and make executable
# ---------------------------------------------------------------------------

echo "==> Copying shell scripts"
# shellcheck disable=SC2206
BIN_SCRIPTS=($BIN_SCRIPTS)
for script in "${BIN_SCRIPTS[@]}"; do
    if [ -f "$BOT_SRC/bin/$script" ]; then
        $SCP "$BOT_SRC/bin/$script" "$VPS:$DEPLOY_BASE/bin/$script"
    fi
done
$SSH "$VPS" chmod +x $DEPLOY_BASE/bin/*.sh

# ---------------------------------------------------------------------------
# 4. Copy config files
# ---------------------------------------------------------------------------

echo "==> Copying config files"
$SCP "$BOT_SRC/repos.yml" "$VPS:$DEPLOY_BASE/repos.yml"
$SCP "$BOT_SRC/profiles.yml" "$VPS:$DEPLOY_BASE/profiles.yml"
$SCP "$BOT_SRC/empty-mcp.json" "$VPS:$DEPLOY_BASE/empty-mcp.json"

# ---------------------------------------------------------------------------
# 5. Copy env template (only if target doesn't exist yet)
# ---------------------------------------------------------------------------

echo "==> Copying env template"
$SSH "$VPS" bash <<REMOTE
if [ ! -f $ENV_DIR/claude-bot.env ]; then
    echo "NOTE: $ENV_DIR/claude-bot.env not found — please copy claude-bot.env.example and fill in tokens"
fi
REMOTE
$SCP "$BOT_SRC/claude-bot.env.example" "$VPS:$ENV_DIR/claude-bot.env.example"

# ---------------------------------------------------------------------------
# 6. Copy .claude/ project files (if profile says so)
# ---------------------------------------------------------------------------

if [ "$DEPLOY_CLAUDE_OVERLAY" = "1" ]; then
    echo "==> Copying .claude/ overlay"
    $SSH "$VPS" mkdir -p $DEPLOY_BASE/claude-overlay/agents
    for f in implementer.md reviewer.md deep-reviewer.md; do
        if [ -f "$REPO_ROOT/.claude/agents/$f" ]; then
            $SCP "$REPO_ROOT/.claude/agents/$f" "$VPS:$DEPLOY_BASE/claude-overlay/agents/$f"
        fi
    done
    if [ -f "$REPO_ROOT/.claude/settings.json" ]; then
        $SCP "$REPO_ROOT/.claude/settings.json" "$VPS:$DEPLOY_BASE/claude-overlay/settings.json"
    fi
else
    echo "==> Skipping .claude/ overlay (disabled in profile)"
fi

# ---------------------------------------------------------------------------
# 7. Install systemd units (if profile says so)
# ---------------------------------------------------------------------------

if [ "$DEPLOY_SYSTEMD" = "1" ]; then
    echo "==> Installing systemd units"

    # Always install the template services that are selected
    if has_service scheduler; then
        $SCP "$BOT_SRC/systemd/claude-scheduler.service" "$VPS:/etc/systemd/system/claude-scheduler.service"
    fi

    if has_service worker; then
        $SCP "$BOT_SRC/systemd/claude-worker@.service" "$VPS:/etc/systemd/system/claude-worker@.service"
        # Patch the worker template with profile-specific resource limits.
        $SSH "$VPS" bash <<REMOTE
set -e
sed -i \
    -e "s/^CPUQuota=.*/CPUQuota=$WORKER_CPU_QUOTA/" \
    -e "s/^MemoryHigh=.*/MemoryHigh=$WORKER_MEMORY_HIGH/" \
    -e "s/^MemoryMax=.*/MemoryMax=$WORKER_MEMORY_MAX/" \
    -e "s/^TasksMax=.*/TasksMax=$WORKER_TASKS_MAX/" \
    -e "s|^WorkingDirectory=.*|WorkingDirectory=$DEPLOY_BASE|" \
    -e "s|^ReadWritePaths=.*|ReadWritePaths=$DEPLOY_BASE /tmp /home/$USER/.claude|" \
    /etc/systemd/system/claude-worker@.service
REMOTE
    fi

    if has_service patrol; then
        $SCP "$BOT_SRC/systemd/claude-patrol.service" "$VPS:/etc/systemd/system/claude-patrol.service"
    fi

    if has_service patrol-timer; then
        $SCP "$BOT_SRC/systemd/claude-patrol.timer" "$VPS:/etc/systemd/system/claude-patrol.timer"
    fi

    if has_service watchdog; then
        $SCP "$BOT_SRC/systemd/claude-watchdog.service" "$VPS:/etc/systemd/system/claude-watchdog.service"
    fi

    if has_service watchdog-timer; then
        $SCP "$BOT_SRC/systemd/claude-watchdog.timer" "$VPS:/etc/systemd/system/claude-watchdog.timer"
    fi

    if has_service self-update; then
        $SCP "$BOT_SRC/systemd/claude-self-update.service" "$VPS:/etc/systemd/system/claude-self-update.service"
    fi

    if has_service self-update-timer; then
        $SCP "$BOT_SRC/systemd/claude-self-update.timer" "$VPS:/etc/systemd/system/claude-self-update.timer"
    fi

    if has_service status; then
        $SCP "$BOT_SRC/systemd/claude-status.service" "$VPS:/etc/systemd/system/claude-status.service"
    fi

    if has_service feishu-bot; then
        $SCP "$BOT_SRC/systemd/claude-feishu-bot.service" "$VPS:/etc/systemd/system/claude-feishu-bot.service"
    fi

    if has_service webhook; then
        $SCP "$BOT_SRC/systemd/claude-webhook.service" "$VPS:/etc/systemd/system/claude-webhook.service"
    fi

    # Patch long-running service units with profile-specific WorkingDirectory
    # and EnvironmentFile path.
    for svc_unit in claude-scheduler.service claude-patrol.service claude-status.service \
                    claude-feishu-bot.service claude-webhook.service; do
        if has_service "${svc_unit%.service}" || has_service "${svc_unit%.service}-timer" 2>/dev/null; then
            $SSH "$VPS" bash -s -- "$svc_unit" "$DEPLOY_BASE" "$ENV_DIR" <<REMOTE
set -e
svc="\$1"; base="\$2"; envdir="\$3"
if [ -f "/etc/systemd/system/\$svc" ]; then
    sed -i \
        -e "s|^WorkingDirectory=.*|WorkingDirectory=\$base|" \
        -e "s|^EnvironmentFile=.*|EnvironmentFile=\$envdir/claude-bot.env|" \
        "/etc/systemd/system/\$svc"
fi
REMOTE
        fi
    done
else
    echo "==> Skipping systemd unit installation (disabled in profile)"
fi

# ---------------------------------------------------------------------------
# 7b. Install sudoers drop-in (if profile says so)
# ---------------------------------------------------------------------------

if [ "$DEPLOY_SYSTEMD" = "1" ] && [ "$DEPLOY_SUDOERS" = "1" ]; then
    echo "==> Installing sudoers drop-in"
    $SSH "$VPS" bash <<REMOTE
if [ -f /etc/sudoers.d/$USER ]; then
    cp -a /etc/sudoers.d/$USER "/etc/sudoers.d/$USER.bak.$(date +%Y%m%dT%H%M%S)"
fi
REMOTE
    $SCP "$BOT_SRC/sudoers/$USER" "$VPS:/etc/sudoers.d/$USER"
    $SSH "$VPS" bash <<REMOTE
chown root:root /etc/sudoers.d/$USER
chmod 0440 /etc/sudoers.d/$USER
visudo -c
REMOTE
else
    echo "==> Skipping sudoers installation (disabled in profile)"
fi

# ---------------------------------------------------------------------------
# 8. Install Python deps (if profile says so)
# ---------------------------------------------------------------------------

if [ "$INSTALL_PYTHON_DEPS" = "1" ]; then
    echo "==> Installing Python dependencies"
    $SSH "$VPS" bash <<REMOTE
set -e
apt-get install -y python3-yaml 2>/dev/null || pip3 install pyyaml
REMOTE
else
    echo "==> Skipping Python dependency installation (disabled in profile)"
fi

# ---------------------------------------------------------------------------
# 9. Reload systemd and enable services (if profile says so)
# ---------------------------------------------------------------------------

if [ "$DEPLOY_SYSTEMD" = "1" ]; then
    echo "==> Reloading systemd and enabling services"
    $SSH "$VPS" bash <<REMOTE
set -e
systemctl daemon-reload

# Enable the selected services.
# For template services (worker@.service), enable the requested number of instances.
REMOTE

    # Enable non-worker, non-timer services
    for svc in scheduler patrol status feishu-bot webhook; do
        if has_service "$svc"; then
            echo "    Enabling claude-$svc"
            $SSH "$VPS" "systemctl enable claude-$svc 2>/dev/null || true"
        fi
    done

    # Enable worker instances
    if has_service worker; then
        for i in $(seq 1 "$WORKERS"); do
            echo "    Enabling claude-worker@$i"
            $SSH "$VPS" "systemctl enable claude-worker@$i 2>/dev/null || true"
        done
    fi

    # Enable timers
    for timer in patrol watchdog self-update; do
        if has_service "${timer}-timer"; then
            echo "    Enabling claude-${timer}.timer"
            $SSH "$VPS" "systemctl enable claude-${timer}.timer 2>/dev/null || true"
        fi
    done

    # Auto-start self-update timer if profile allows
    if [ "$ENABLE_SELF_UPDATE_TIMER" = "1" ]; then
        $SSH "$VPS" bash <<REMOTE
if [ -f $ENV_DIR/claude-bot.env ]; then
    systemctl start claude-self-update.timer 2>/dev/null || true
fi
REMOTE
    fi
else
    echo "==> Skipping systemd reload (disabled in profile)"
fi

echo ""
echo "==> Deploy complete (profile: $_PROFILE_NAME)."
echo ""
echo "Deploy base: $DEPLOY_BASE"
echo "Env dir:     $ENV_DIR"
echo "Services:    $SERVICES"
echo ""
echo "Next steps on the VPS:"
echo "  1. Fill in $ENV_DIR/claude-bot.env (GH_TOKEN, etc.)"
echo "  2. Set up /home/$USER/.claude/settings.json with Z.AI API key"
if [ "$DEPLOY_SYSTEMD" = "1" ]; then
    echo "  3. Start services:"
    for svc in scheduler patrol status feishu-bot webhook; do
        if has_service "$svc"; then
            echo "       systemctl enable --now claude-$svc"
        fi
    done
    if has_service worker; then
        for i in $(seq 1 "$WORKERS"); do
            echo "       systemctl enable --now claude-worker@$i"
        done
    fi
    echo "  4. Watch logs:"
    if has_service scheduler; then
        echo "       journalctl -fu claude-scheduler"
    fi
    if has_service worker; then
        echo "       journalctl -fu claude-worker@1"
    fi
fi

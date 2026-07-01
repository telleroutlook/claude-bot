#!/usr/bin/env bash
# tests/test_profiles.sh — unit tests for the deployment profile system.
#
# Tests profile loading, validation, defaults, overrides, and shell output
# from bin/load-profile.py.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SRC_DIR="$(cd "$HERE/.." && pwd)"
LOADER="$SRC_DIR/bin/load-profile.py"
PROFILES_YML="$SRC_DIR/profiles.yml"

PASS=0
FAIL=0
ok()  { echo "PASS: $1"; PASS=$((PASS + 1)); }
bad() { echo "FAIL: $1"; FAIL=$((FAIL + 1)); }

echo "── deployment profile system tests ──"

# 0. profiles.yml exists and is valid YAML.
if [ -f "$PROFILES_YML" ]; then
    ok "profiles.yml exists"
else
    bad "profiles.yml not found at $PROFILES_YML"
fi

if python3 -c "import yaml; yaml.safe_load(open('$PROFILES_YML'))" 2>/dev/null; then
    ok "profiles.yml is valid YAML"
else
    bad "profiles.yml is not valid YAML"
fi

# 1. Default profile (production) loads successfully.
output=$(PROFILE=production python3 "$LOADER")
if echo "$output" | grep -q "DEPLOY_BASE=/srv/claude-bot"; then
    ok "production profile has correct DEPLOY_BASE"
else
    bad "production profile missing or wrong DEPLOY_BASE"
fi

# 2. Production profile has all services.
if echo "$output" | grep -q "SERVICES="; then
    ok "production profile outputs SERVICES"
else
    bad "production profile missing SERVICES"
fi

# 3. Production includes scheduler and worker.
if echo "$output" | grep -qP "^SERVICES=.*\bscheduler\b"; then
    ok "production includes scheduler service"
else
    bad "production missing scheduler in SERVICES"
fi

if echo "$output" | grep -qP "^SERVICES=.*\bworker\b"; then
    ok "production includes worker service"
else
    bad "production missing worker in SERVICES"
fi

# 4. Production includes feishu-bot and webhook.
if echo "$output" | grep -qP "^SERVICES=.*\bfeishu-bot\b"; then
    ok "production includes feishu-bot service"
else
    bad "production missing feishu-bot in SERVICES"
fi

if echo "$output" | grep -qP "^SERVICES=.*\bwebhook\b"; then
    ok "production includes webhook service"
else
    bad "production missing webhook in SERVICES"
fi

# 5. Staging profile has reduced services.
staging_output=$(PROFILE=staging python3 "$LOADER")
if echo "$staging_output" | grep -q "DEPLOY_BASE=/srv/claude-bot-staging"; then
    ok "staging profile overrides DEPLOY_BASE"
else
    bad "staging profile DEPLOY_BASE wrong or missing"
fi

if echo "$staging_output" | grep -qP "^SERVICES=.*\bpatrol\b"; then
    bad "staging should NOT include patrol"
else
    ok "staging excludes patrol"
fi

if echo "$staging_output" | grep -qP "^DEPLOY_CLAUDE_OVERLAY=0"; then
    ok "staging disables claude overlay"
else
    bad "staging should have DEPLOY_CLAUDE_OVERLAY=0"
fi

# 6. Minimal profile has only scheduler + worker.
minimal_output=$(PROFILE=minimal python3 "$LOADER")
if echo "$minimal_output" | grep -qP "^SERVICES=.*\bscheduler\b"; then
    ok "minimal includes scheduler"
else
    bad "minimal should include scheduler"
fi

if echo "$minimal_output" | grep -qP "^SERVICES=.*\bworker\b"; then
    ok "minimal includes worker"
else
    bad "minimal should include worker"
fi

# Minimal should NOT include patrol, feishu-bot, webhook, etc.
for svc in patrol watchdog self-update status feishu-bot webhook; do
    if echo "$minimal_output" | grep -qP "^SERVICES=.*\b${svc}\b"; then
        bad "minimal should NOT include $svc"
    else
        ok "minimal excludes $svc"
    fi
done

# 7. Minimal has reduced memory limits.
if echo "$minimal_output" | grep -qP "^WORKER_MEMORY_HIGH=2G"; then
    ok "minimal overrides WORKER_MEMORY_HIGH to 2G"
else
    bad "minimal WORKER_MEMORY_HIGH should be 2G"
fi

# 8. Dev profile has no services and no systemd.
dev_output=$(PROFILE=dev python3 "$LOADER")
if echo "$dev_output" | grep -qP "^SERVICES=$"; then
    ok "dev profile has empty SERVICES"
else
    bad "dev profile should have empty SERVICES"
fi

if echo "$dev_output" | grep -qP "^DEPLOY_SYSTEMD=0"; then
    ok "dev disables systemd deployment"
else
    bad "dev should have DEPLOY_SYSTEMD=0"
fi

if echo "$dev_output" | grep -qP "^INSTALL_PYTHON_DEPS=0"; then
    ok "dev disables Python dep installation"
else
    bad "dev should have INSTALL_PYTHON_DEPS=0"
fi

# 9. --key flag returns a single value.
val=$(PROFILE=production python3 "$LOADER" --key deploy_base)
if [ "$val" = "/srv/claude-bot" ]; then
    ok "--key deploy_base returns correct value"
else
    bad "--key deploy_base returned '$val', expected '/srv/claude-bot'"
fi

# 10. --key with shell-style uppercase key name.
val=$(PROFILE=production python3 "$LOADER" --key DEPLOY_BASE)
if [ "$val" = "/srv/claude-bot" ]; then
    ok "--key DEPLOY_BASE (uppercase) works"
else
    bad "--key DEPLOY_BASE (uppercase) returned '$val'"
fi

# 11. --key for a list value returns space-separated string.
val=$(PROFILE=production python3 "$LOADER" --key workers)
if [ "$val" = "1" ]; then
    ok "--key workers returns '1'"
else
    bad "--key workers returned '$val', expected '1'"
fi

# 12. --key for boolean value returns 0 or 1.
val=$(PROFILE=production python3 "$LOADER" --key deploy_systemd)
if [ "$val" = "1" ]; then
    ok "--key deploy_systemd returns '1' for production"
else
    bad "--key deploy_systemd returned '$val', expected '1'"
fi

val=$(PROFILE=dev python3 "$LOADER" --key deploy_systemd)
if [ "$val" = "0" ]; then
    ok "--key deploy_systemd returns '0' for dev"
else
    bad "--key deploy_systemd (dev) returned '$val', expected '0'"
fi

# 13. --list shows all profiles.
list_output=$(python3 "$LOADER" --list)
for profile in production staging minimal dev; do
    if echo "$list_output" | grep -q "$profile"; then
        ok "--list includes $profile"
    else
        bad "--list missing $profile"
    fi
done

# 14. --validate for a valid profile exits 0.
if PROFILE=production python3 "$LOADER" --validate; then
    ok "--validate production exits 0"
else
    bad "--validate production should exit 0"
fi

if PROFILE=minimal python3 "$LOADER" --validate; then
    ok "--validate minimal exits 0"
else
    bad "--validate minimal should exit 0"
fi

# 15. --validate for a non-existent profile exits 1.
if PROFILE=nonexistent python3 "$LOADER" --validate 2>/dev/null; then
    bad "--validate nonexistent should exit 1"
else
    ok "--validate nonexistent exits 1"
fi

# 16. Loading non-existent profile exits non-zero.
if PROFILE=nonexistent python3 "$LOADER" 2>/dev/null; then
    bad "loading non-existent profile should fail"
else
    ok "loading non-existent profile fails"
fi

# 17. Default profile (no PROFILE env set) loads production.
default_output=$(unset PROFILE && python3 "$LOADER")
if echo "$default_output" | grep -q "DEPLOY_BASE=/srv/claude-bot"; then
    ok "default profile (unset PROFILE) loads production"
else
    bad "default profile should load production"
fi

# 18. Boolean values are 0 or 1, not True/False.
for profile in production staging minimal dev; do
    p_output=$(PROFILE="$profile" python3 "$LOADER")
    if echo "$p_output" | grep -qP "True|False"; then
        bad "$profile output contains Python booleans (True/False)"
    else
        ok "$profile output uses 0/1 for booleans"
    fi
done

# 19. Profile output includes WORKERS.
if echo "$output" | grep -q "^WORKERS="; then
    ok "production output includes WORKERS"
else
    bad "production output missing WORKERS"
fi

# 20. staging ENABLE_SELF_UPDATE_TIMER is 0.
if echo "$staging_output" | grep -qP "^ENABLE_SELF_UPDATE_TIMER=0"; then
    ok "staging disables self-update timer"
else
    bad "staging should have ENABLE_SELF_UPDATE_TIMER=0"
fi

# 21. --validate-profile CLI flag works.
if python3 "$LOADER" --validate-profile staging; then
    ok "--validate-profile staging exits 0"
else
    bad "--validate-profile staging should exit 0"
fi

# 22. --list-profiles CLI flag works.
list_output=$(python3 "$LOADER" --list-profiles 2>&1)
for profile in production staging minimal dev; do
    if echo "$list_output" | grep -q "$profile"; then
        ok "--list-profiles includes $profile"
    else
        bad "--list-profiles missing $profile"
    fi
done

# 23. --help flag works.
if python3 "$LOADER" --help 2>&1 | grep -qi "usage"; then
    ok "loader --help shows usage"
else
    bad "loader --help should show usage"
fi

# 24. Invalid YAML in profiles.yml is caught.
tmp_dir="$(mktemp -d)"
bad_yaml="$tmp_dir/profiles.yml"
echo "{" > "$bad_yaml"  # invalid YAML
# Create a wrapper that patches PROFILES_PATH before loading.
bad_loader="$tmp_dir/load-profile.py"
sed "s|^PROFILES_PATH = .*|PROFILES_PATH = \"$bad_yaml\"|" "$LOADER" > "$bad_loader"
if python3 "$bad_loader" --profile production 2>/dev/null; then
    bad "invalid YAML should be rejected"
else
    ok "invalid YAML is rejected with non-zero exit"
fi
rm -rf "$tmp_dir"

# 25. All profiles have description field.
for profile in production staging minimal dev; do
    desc=$(python3 -c "
import yaml
data = yaml.safe_load(open('$PROFILES_YML'))
p = data.get('profiles', {}).get('$profile', {})
print(p.get('description', ''))
")
    if [ -n "$desc" ]; then
        ok "$profile has description"
    else
        bad "$profile missing description"
    fi
done

echo ""
echo "──"
echo "results: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]

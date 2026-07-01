#!/usr/bin/env python3
"""bin/load-profile.py — parse profiles.yml and output profile values.

Usage:
    # Print all profile keys as KEY=VALUE (shell-safe).
    python3 bin/load-profile.py [--profile NAME] [--key KEY]

    # --profile NAME    Select profile (default: PROFILE env var or 'production')
    # --key KEY         Print a single key's value (for inline use)
    # --list            List available profile names
    # --validate        Validate the selected profile, exit 0/1

Output format (without --key):
    DEPLOY_BASE=/srv/claude-bot
    USER=claudebot
    ENV_DIR=/etc/claude-bot
    WORKERS=1
    WORKER_CPU_QUOTA=250%
    WORKER_MEMORY_HIGH=4G
    WORKER_MEMORY_MAX=6G
    WORKER_TASKS_MAX=300
    WORKER_TIMEOUT_STOP=3600
    SCHEDULER_RESTART_SEC=10
    SERVICES=scheduler worker patrol ...
    DEPLOY_SYSTEMD=1
    DEPLOY_SUDOERS=1
    DEPLOY_CLAUDE_OVERLAY=1
    INSTALL_PYTHON_DEPS=1
    ENABLE_SELF_UPDATE_TIMER=1

Values are uppercased and converted to shell-safe formats:
    - lists become space-separated strings
    - booleans become 0/1
    - numbers remain as-is
    - strings are used as-is
"""

import os
import sys
import yaml

PROFILES_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "profiles.yml",
)


def load_profiles(path=PROFILES_PATH):
    """Load and return the profiles.yml dict."""
    with open(path) as f:
        return yaml.safe_load(f)


def resolve_profile(config, name):
    """Resolve a profile by merging defaults with the named profile.

    Returns a flat dict of resolved values, or None if the profile doesn't exist.
    """
    profiles = config.get("profiles", {})
    defaults = config.get("defaults", {})

    if name not in profiles:
        return None

    # Deep-ish merge: start with defaults, overlay with profile.
    resolved = {}
    for k, v in defaults.items():
        resolved[k] = v
    for k, v in profiles[name].items():
        if k == "description":
            continue  # metadata, not a config value
        resolved[k] = v

    return resolved


def to_shell_key(key):
    """Convert a YAML key to an uppercase shell variable name."""
    return key.upper()


def to_shell_value(value):
    """Convert a Python value to a shell-safe string."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    return str(value)


def format_profile(resolved):
    """Format a resolved profile as KEY=VALUE lines for shell consumption."""
    lines = []
    for key, value in sorted(resolved.items()):
        shell_key = to_shell_key(key)
        shell_val = to_shell_value(value)
        lines.append(f"{shell_key}={shell_val}")
    return "\n".join(lines)


def list_profiles(config):
    """List available profile names with descriptions."""
    profiles = config.get("profiles", {})
    for name, data in sorted(profiles.items()):
        desc = data.get("description", "")
        print(f"{name}: {desc}")


def validate_profile(config, name):
    """Validate a profile has all required fields. Exits 0 on success, 1 on failure."""
    resolved = resolve_profile(config, name)
    if resolved is None:
        print(f"ERROR: profile '{name}' not found in profiles.yml", file=sys.stderr)
        available = list(config.get("profiles", {}).keys())
        if available:
            print(f"Available profiles: {', '.join(available)}", file=sys.stderr)
        return False

    # Check required fields
    required = ["deploy_base", "user", "services"]
    missing = [f for f in required if f not in resolved]
    if missing:
        print(f"ERROR: profile '{name}' is missing required fields: {', '.join(missing)}",
              file=sys.stderr)
        return False

    print(f"Profile '{name}' is valid")
    return True


def main():
    args = sys.argv[1:]

    # Parse flags
    profile_name = None
    single_key = None
    do_list = False
    do_validate = False

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--profile" and i + 1 < len(args):
            profile_name = args[i + 1]
            i += 2
        elif arg == "--key" and i + 1 < len(args):
            single_key = args[i + 1]
            i += 2
        elif arg == "--list" or arg == "--list-profiles":
            do_list = True
            i += 1
        elif arg == "--validate" or arg == "--validate-profile":
            do_validate = True
            # --validate-profile NAME also accepts the name as the next arg
            if arg == "--validate-profile" and i + 1 < len(args) and not args[i + 1].startswith("-"):
                profile_name = args[i + 1]
                i += 2
            else:
                i += 1
        elif arg == "--help" or arg == "-h":
            print(__doc__)
            sys.exit(0)
        elif arg.startswith("--"):
            print(f"Unknown option: {arg}", file=sys.stderr)
            sys.exit(2)
        else:
            i += 1

    # Load config
    try:
        config = load_profiles()
    except FileNotFoundError:
        print(f"ERROR: {PROFILES_PATH} not found", file=sys.stderr)
        sys.exit(1)
    except yaml.YAMLError as e:
        print(f"ERROR: failed to parse profiles.yml: {e}", file=sys.stderr)
        sys.exit(1)

    # List mode
    if do_list:
        list_profiles(config)
        sys.exit(0)

    # Resolve profile name
    if profile_name is None:
        profile_name = os.environ.get("PROFILE", "production")

    # Validate mode
    if do_validate:
        ok = validate_profile(config, profile_name)
        sys.exit(0 if ok else 1)

    # Resolve
    resolved = resolve_profile(config, profile_name)
    if resolved is None:
        print(f"ERROR: profile '{profile_name}' not found", file=sys.stderr)
        available = list(config.get("profiles", {}).keys())
        if available:
            print(f"Available profiles: {', '.join(available)}", file=sys.stderr)
        sys.exit(1)

    # Single key mode
    if single_key is not None:
        # Look up by original key (case-insensitive)
        found = None
        for key, value in resolved.items():
            if key.lower() == single_key.lower() or to_shell_key(key) == single_key.upper():
                found = to_shell_value(value)
                break
        if found is None:
            print(f"ERROR: key '{single_key}' not found in profile '{profile_name}'",
                  file=sys.stderr)
            sys.exit(1)
        print(found)
        sys.exit(0)

    # Full output
    print(format_profile(resolved))


if __name__ == "__main__":
    main()

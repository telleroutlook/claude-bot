#!/usr/bin/env python3
"""
ModelRegistry — single source of truth for model tier configurations.

Replaces scattered hardcoded model aliases and effective model strings that
were previously duplicated across scheduler.py, worker.py, patrol.py,
claude_ops.py, and db.py.

Usage::

    from model_registry import (
        model_for_tier,           # (alias, effective_model) tuple
        DEFAULT_AI_MODEL,         # glm-5.2 — used for call_ai, scoring, patrol
        REVIEW_MODEL,             # glm-5.2 — used for code review (always opus)
        ESCALATION_MODEL_ALIAS,   # opus   — used when retry_count >= 2 or hard/deep
        ESCALATION_EFFECTIVE_MODEL,  # glm-5.2 — maps to escalation alias
        HIGH_PEAK_FALLBACK_MODEL,  # glm-5-turbo — lighter fallback during peak
    )
"""

import os

# ---------------------------------------------------------------------------
# Model tier definitions: tier -> (alias, effective_model)
#
# - model_alias: short name used in Claude Code settings.json mappings
# - effective_model: the actual model identifier sent to the provider API
# ---------------------------------------------------------------------------

MODEL_CONFIGS: dict[str, dict[str, str]] = {
    "hard": {
        "model_alias": "opus",
        "effective_model": "glm-5.2[1m]",
    },
    "normal": {
        "model_alias": "sonnet",
        "effective_model": "glm-4.7",
    },
    "docs": {
        "model_alias": "haiku",
        "effective_model": "glm-4.7",
    },
}

# ---------------------------------------------------------------------------
# Well-known model constants for cross-cutting use-cases
# ---------------------------------------------------------------------------

#: Default model string for AI planning/analysis calls (scoring, patrol, diagnosis)
DEFAULT_AI_MODEL: str = "glm-5.2"

#: Model string used for code review — always opus regardless of tier
REVIEW_MODEL: str = "glm-5.2"

#: Model alias used for escalation (retry_count >= 2, hard tier, deep review)
ESCALATION_MODEL_ALIAS: str = "opus"

#: Effective model identifier for escalation
ESCALATION_EFFECTIVE_MODEL: str = "glm-5.2"

#: Fallback model during high-peak windows to avoid 429s
HIGH_PEAK_FALLBACK_MODEL: str = os.environ.get("HIGH_PEAK_FALLBACK_MODEL", "glm-5-turbo")

#: Model alias for cross-repo org coherence patrol (configurable via env)
ORG_COHERENCE_MODEL_ALIAS: str = os.environ.get("ORG_COHERENCE_MODEL", "opus")

#: Effective GLM model string for cross-repo org coherence patrol API calls
ORG_COHERENCE_EFFECTIVE_MODEL: str = os.environ.get(
    "ORG_COHERENCE_EFFECTIVE_MODEL", ESCALATION_EFFECTIVE_MODEL,
)

#: Model alias for cross-repo feature dependency patrol (configurable via env)
CROSS_REPO_DEPS_MODEL_ALIAS: str = os.environ.get("CROSS_REPO_DEPS_MODEL", "opus")

#: Effective GLM model string for cross-repo feature dependency patrol API calls
CROSS_REPO_DEPS_EFFECTIVE_MODEL: str = os.environ.get(
    "CROSS_REPO_DEPS_EFFECTIVE_MODEL", ESCALATION_EFFECTIVE_MODEL,
)

# All recognized tier names
TIERS: tuple[str, ...] = tuple(MODEL_CONFIGS.keys())


# ---------------------------------------------------------------------------
# Lookup helpers
# ---------------------------------------------------------------------------

def model_for_tier(model_tier: str) -> tuple[str, str]:
    """Return ``(model_alias, effective_model)`` for the given tier.

    Mirrors the previous ``scheduler.model_for_tier`` signature so callers
    can swap the import with no other changes.

    Raises ``KeyError`` for unknown tiers.
    """
    cfg = MODEL_CONFIGS[model_tier]
    return cfg["model_alias"], cfg["effective_model"]


def model_alias_for_tier(model_tier: str) -> str:
    """Return the model alias (e.g. ``"opus"``, ``"sonnet"``) for a tier."""
    return MODEL_CONFIGS[model_tier]["model_alias"]


def effective_model_for_tier(model_tier: str) -> str:
    """Return the effective model string (e.g. ``"glm-5.2[1m]"``) for a tier."""
    return MODEL_CONFIGS[model_tier]["effective_model"]


def tier_for_alias(model_alias: str) -> str | None:
    """Reverse lookup: return the tier name for a given model alias, or None."""
    for tier, cfg in MODEL_CONFIGS.items():
        if cfg["model_alias"] == model_alias:
            return tier
    return None


def get_provider_model_seed_rows(provider: str = "zai-glm") -> list[tuple]:
    """Return seed rows for the ``provider_model_state`` table.

    Each row is ``(provider, model_tier, model_alias, effective_model,
    effective_concurrency)`` matching the existing INSERT OR IGNORE in
    ``db.SCHEMA``.
    """
    rows = []
    for tier, cfg in MODEL_CONFIGS.items():
        rows.append((
            provider,
            tier,
            cfg["model_alias"],
            cfg["effective_model"],
            1,  # effective_concurrency
        ))
    return rows

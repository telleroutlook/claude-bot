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
        # judge-must-be-stronger-than-executor (issue #208):
        judge_model_stronger_than,      # pick a strictly stronger judge EFFECTIVE model
        judge_alias_stronger_than,      # pick a strictly stronger judge ALIAS
        is_judge_stronger_than_executor,
        requires_meta_judge,
        META_JUDGE_MODEL,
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

#: Meta-judge model — strictly stronger than every executor and every judge.
#: Used to adversarially refute judge verdicts on critical paths (security,
#: self-modifying code, migrations) per issue #208 rule 3. Configurable so ops
#: can point it at whichever strongest endpoint is available.
META_JUDGE_MODEL: str = os.environ.get("META_JUDGE_MODEL", "gpt-5.5-highest")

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


# ---------------------------------------------------------------------------
# Model strength ranking — judge-must-be-stronger-than-executor (issue #208)
# ---------------------------------------------------------------------------
#
# Principle: every layer that JUDGES another layer's work must use a strictly
# stronger model than the executor whose work it is judging. The helpers below
# encode a single strength ordering and guarantee that a selected judge is
# always stronger than its executor, so the invariant is enforced in code
# rather than relying on each call site to remember it.

class NoStrongerModelError(RuntimeError):
    """Raised when no strictly-stronger model exists for the given executor.

    The executor is already at the top of the available ladder — the caller
    must escalate to the meta-judge provider (issue #208 rule 3).
    """


#: Strength ordering of every model that can appear as an executor or a judge.
#: Higher number = stronger. Context-window suffixes (e.g. ``[1m]``) are
#: stripped before comparison — they extend context, not reasoning strength.
#:
#: Two families are ranked on a single ladder so cross-family judgment is
#: well-defined: a gpt-5.5 judge may not review a gpt-5.5 executor (equal),
#: and nothing below glm-5.2 may act as a judge (issue #208 tier table).
MODEL_STRENGTH: dict[str, int] = {
    # --- executor tier (cheapest — does the actual code writing) ---
    "glm-5-turbo": 10,      # high-peak fallback / lightest executor
    "gpt-5.4-mini": 10,     # codex docs executor
    "glm-4.7": 20,          # normal/docs executor
    # --- judge tier (reviews / empty-diff judgment / verify-first) ---
    "glm-5.2": 40,          # hard executor AND default judge
    "gpt-5.5": 40,          # codex escalation / judge tier
    # --- meta-judge tier (adversarial refute of judge verdicts) ---
    META_JUDGE_MODEL: 50,
}

#: Labels that mark a job as a critical path requiring the meta-judge rather
#: than the plain judge (issue #208 rule 3): security-sensitive PRs,
#: self-modifying code, and schema migrations.
META_JUDGE_TRIGGER_LABELS: frozenset[str] = frozenset({
    "claude-hard", "security", "self-edit", "self-fix", "migration",
})

#: Minimum strength a model must have to act as a judge (issue #208 tier table).
JUDGE_TIER_FLOOR: int = 40


def normalize_model(model: str) -> str:
    """Strip context-window / variant suffixes for strength comparison.

    ``"glm-5.2[1m]"`` → ``"glm-5.2"``. Unknown shapes pass through unchanged.
    """
    if not model:
        return model
    # Drop a trailing ``[...]`` bracketed suffix (e.g. the 1M-context marker).
    if "[" in model:
        return model.split("[", 1)[0].strip()
    return model.strip()


def model_strength(model: str) -> int:
    """Return the integer strength rank of ``model``.

    Unknown models default to ``JUDGE_TIER_FLOOR`` so a novel executor can never
    accidentally be judged by a weaker model — the safe direction is to
    *over*-estimate the executor's strength (issue #208 fail-safe).
    """
    return MODEL_STRENGTH.get(normalize_model(model), JUDGE_TIER_FLOOR)


def effective_model_for_alias(model_alias: str) -> str:
    """Return the effective model string backing a Claude Code model alias.

    ``"opus"`` → ``"glm-5.2[1m]"``, ``"sonnet"``/``"haiku"`` → ``"glm-4.7"``.
    Strings that are already effective model identifiers (e.g. ``"glm-5-turbo"``)
    are returned unchanged so callers can pass either form.
    """
    for cfg in MODEL_CONFIGS.values():
        if cfg["model_alias"] == model_alias:
            return cfg["effective_model"]
    return model_alias


def alias_for_effective_model(effective_model: str) -> str | None:
    """Reverse lookup: the Claude Code alias for an effective model, or None."""
    norm = normalize_model(effective_model)
    for cfg in MODEL_CONFIGS.values():
        if normalize_model(cfg["effective_model"]) == norm:
            return cfg["model_alias"]
    return None


def is_judge_stronger_than_executor(judge_model: str, executor_model: str) -> bool:
    """True iff ``judge_model`` is STRICTLY stronger than ``executor_model``."""
    return model_strength(judge_model) > model_strength(executor_model)


def judge_model_stronger_than(executor_model: str) -> str:
    """Return the weakest model STRICTLY stronger than ``executor_model``.

    The result is always at least ``JUDGE_TIER_FLOOR`` strength — executors are
    never judged by a sub-judge-tier model (issue #208 tier table). Raises
    :class:`NoStrongerModelError` if the executor is already at the meta-judge
    tier (nothing stronger is configured).
    """
    exec_strength = model_strength(executor_model)
    # Candidate judges: every model at or above the judge tier, sorted weakest-first.
    candidates = sorted(
        (m for m, s in MODEL_STRENGTH.items() if s >= JUDGE_TIER_FLOOR and s > exec_strength),
        key=lambda m: MODEL_STRENGTH[normalize_model(m)],
    )
    if not candidates:
        raise NoStrongerModelError(
            f"no model strictly stronger than {executor_model!r} is configured "
            f"(strength={exec_strength}); it is already at the top tier"
        )
    return candidates[0]


def judge_alias_stronger_than(executor_alias: str) -> str:
    """Return a Claude Code model alias STRICTLY stronger than ``executor_alias``.

    Maps the executor alias to its effective model, selects a strictly stronger
    judge model, then maps back to the alias that invokes it via ``--model``.
    Raises :class:`NoStrongerModelError` when the executor is already at the
    alias ceiling (e.g. ``opus``) — the caller must then escalate to the
    meta-judge provider, which accepts an arbitrary model string.
    """
    executor_effective = effective_model_for_alias(executor_alias)
    judge_effective = judge_model_stronger_than(executor_effective)
    alias = alias_for_effective_model(judge_effective)
    if alias is None:
        raise NoStrongerModelError(
            f"judge model {judge_effective!r} (stronger than {executor_alias!r}) "
            f"has no Claude Code alias — escalate via the meta-judge provider"
        )
    return alias


def requires_meta_judge(labels) -> bool:
    """True if the job's labels mark a critical path needing the meta-judge.

    Critical paths (issue #208 rule 3): security-sensitive PRs, self-modifying
    code, and schema migrations. ``labels`` may be any iterable of label names.
    """
    return bool(set(META_JUDGE_TRIGGER_LABELS).intersection(labels or ()))

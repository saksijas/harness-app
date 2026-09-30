"""INFRA-186: Model tier characterization from config; exact aliases here, not prose."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

_VALID_EFFORTS = frozenset({"low", "medium", "high"})
#: Tier names every ``config/model-tiers.yaml`` must define. A config is
#: free to define MORE (INFRA-476 added ``opus`` to the committed file);
#: what must never happen is one of these three disappearing, because
#: subagent packets (``subagent_packets.PACKET_MODEL_TIERS``) and the
#: role templates name them directly.
_REQUIRED_TIERS = frozenset({"haiku", "sonnet", "fable"})
#: INFRA-476: the tier names the RUNTIME itself recognizes, independent
#: of any config file -- the one list ``claude._MODEL_TIERS`` (parsing a
#: model name back out of a launch command) and ``config.
#: _DEFAULT_TOPOLOGY_TIER_NAMES`` (the known-tier fallback used when a
#: config root has no readable ``model-tiers.yaml``) both read, so the
#: two sides can never drift the way they did before this issue: the
#: runtime already knew ``opus`` while the config did not, which is why
#: setting a template to ``model_tier: opus`` was diagnosed as unknown.
KNOWN_TIER_NAMES: tuple[str, ...] = ("fable", "haiku", "opus", "sonnet")


@dataclass(frozen=True, slots=True)
class ModelTier:
    """Characterized model tier with Agent-tool model alias and default effort."""

    name: str
    model: str
    default_effort: str
    policy: str


def load_model_tiers(path: Path) -> dict[str, ModelTier]:
    """Load and validate model tier configuration from YAML.

    Raises ValueError if:
    - Document is missing or not a mapping
    - Missing 'tiers' key
    - Any of {haiku, sonnet, fable} is missing
    - Any tier has empty/non-string model or effort
    - Any effort is not in {low, medium, high}
    - Any policy is empty/non-string

    INFRA-476: a tier BEYOND the required three is loaded and validated
    like any other rather than refused. A config root whose file still
    predates a newly configured tier therefore keeps loading -- only the
    template naming the tier it does not define is diagnosed, by name,
    instead of the whole file becoming unreadable and every tier's
    configured effort silently reverting to the unconfigured default.
    """
    with path.open(encoding="utf-8") as stream:
        document = yaml.safe_load(stream)

    if not isinstance(document, dict):
        raise ValueError("model tier configuration must be a mapping")

    if "tiers" not in document:
        raise ValueError("model tier configuration must contain 'tiers' key")

    raw_tiers = document["tiers"]
    if not isinstance(raw_tiers, dict):
        raise ValueError("'tiers' must be a mapping")

    tier_names = set(raw_tiers.keys())
    missing = _REQUIRED_TIERS - tier_names
    if missing:
        required = sorted(_REQUIRED_TIERS)
        raise ValueError(
            "model tier configuration must define at least the tiers "
            f"{required}; missing: {sorted(missing)}"
        )
    if not all(isinstance(name, str) and name for name in tier_names):
        raise ValueError("every tier name must be a non-empty string")

    tiers: dict[str, ModelTier] = {}
    for tier_name in sorted(tier_names):
        raw_tier = raw_tiers[tier_name]
        if not isinstance(raw_tier, dict):
            raise ValueError(f"tier '{tier_name}' must be a mapping")

        # Validate and extract model
        model = raw_tier.get("model")
        if not isinstance(model, str) or not model:
            raise ValueError(
                f"tier '{tier_name}' model must be a non-empty string"
            )

        # Validate and extract default_effort
        effort = raw_tier.get("default_effort")
        if not isinstance(effort, str) or not effort:
            raise ValueError(
                f"tier '{tier_name}' default_effort must be a non-empty string"
            )
        if effort not in _VALID_EFFORTS:
            valid = sorted(_VALID_EFFORTS)
            raise ValueError(
                f"tier '{tier_name}' effort must be one of {valid}, got '{effort}'"
            )

        # Validate and extract policy
        policy = raw_tier.get("policy")
        if not isinstance(policy, str) or not policy:
            raise ValueError(
                f"tier '{tier_name}' policy must be a non-empty string"
            )

        tiers[tier_name] = ModelTier(
            name=tier_name,
            model=model,
            default_effort=effort,
            policy=policy,
        )

    return tiers

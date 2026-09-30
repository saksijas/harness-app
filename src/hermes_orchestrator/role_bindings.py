"""Validated neutral role bindings (roles stable, runtimes/models replaceable).

Implements the compatibility facade described in
``docs/superpowers/specs/2026-09-06-role-runtime-experimentation-design.md``,
sections "Seat configuration and capabilities" and "Neutral role contracts".
Roles (``orchestrator``, ``implementer``, ``merger``) are durable authority
contracts; role packages, runtimes, and models are replaceable data resolved
through :class:`RoleBindingsConfig`. Validation - unknown runtime adapters,
missing role capabilities, and capabilities a runtime does not provide -
happens at binding construction / ``resolve`` time, before any admission.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hermes_orchestrator.role_runtime_adapters import (
    capabilities_for_runtime,
    known_runtimes,
)
from hermes_orchestrator.runtime_adapters import ROLE_REQUIREMENTS as _ROLE_REQUIREMENTS

Role = Literal["orchestrator", "implementer", "merger"]

# Bounded-token grammar for a role binding's ``provider`` field. Mirrors
# ``orchestrator_workspace._MODEL_OR_PROVIDER_TOKEN`` byte for byte
# (letters, digits, '.', '_', '-'; must start with an alnum; same 64-char
# bound) -- the exact grammar ``hermes_pane_command`` re-validates a
# materialized package's provider against before it can ride the hermes
# pane's argv. Duplicated here rather than imported: importing
# ``orchestrator_workspace`` from this module would create a cycle
# (``orchestrator_workspace`` sits downstream of role bindings, through
# role-package/launch-package resolution). Kept honest by
# ``tests/test_role_bindings.py`` comparing the two patterns' source
# text directly.
_PROVIDER_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Runtimes whose adapter accepts an explicit ``provider`` role input
# (INFRA-215 Slice A, alternate-provider canary). Every other runtime in
# ``RUNTIME_ADAPTER_CAPABILITIES`` has its provider fixed by its own
# dedicated authentication flow (``claude-code``: Claude Code's own
# login; ``codex``: Codex's own auth) -- accepting a provider override
# for either would silently disagree with the credential that runtime
# actually authenticates through. Deliberately a small, explicit set
# rather than a new capability token: provider selection is a
# launch-argument concern specific to the hermes adapter's own CLI
# grammar (see ``orchestrator_workspace.hermes_pane_command``), not a
# structured-control-style capability another adapter could grow into.
_PROVIDER_SELECTABLE_RUNTIMES: frozenset[str] = frozenset({"hermes"})

# Runtime adapter capabilities: data, not code -- kept here for backward-
# compatible introspection, but derived from (never a second copy of)
# ``role_runtime_adapters``'s registry, the single source of truth
# INFRA-393 gives every "merger == codex" call site instead of a literal.
RUNTIME_ADAPTER_CAPABILITIES: dict[str, tuple[str, ...]] = {
    runtime: capabilities_for_runtime(runtime) or ()
    for runtime in known_runtimes()
}

# Capabilities every seat of a given role must be able to exercise.
# Derived alias (INFRA-393): the single source of truth is
# ``runtime_adapters.ROLE_REQUIREMENTS``, which also covers ``harness``
# for ``role_topology.KIND_REQUIRED_CAPABILITIES`` -- restated here as
# exactly this dict's three keys/values, unchanged.
ROLE_REQUIRED_CAPABILITIES: dict[Role, tuple[str, ...]] = {
    role: _ROLE_REQUIREMENTS[role].required_capabilities
    for role in ("orchestrator", "implementer", "merger")
}


class RoleBinding(BaseModel):
    """A concrete, validated binding of a stable role to a runtime and model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Role
    runtime: str = Field(min_length=1)
    model: str = Field(min_length=1)
    role_package: str = Field(min_length=1)
    # Declared capabilities of the seat. Defaults to the runtime adapter's
    # full declared capability set when omitted.
    capabilities: tuple[str, ...] = Field(default=())
    # Only meaningful for the implementer role.
    max_slices: int | None = Field(default=None, ge=1, le=6)
    # Configurable role inputs (operator item 4). ``None``/empty means "use
    # today's hard-coded per-role default" -- resolved downstream by the
    # seat-provisioning glue (``seat_packages.SeatPackageBinder``), never
    # baked into this model's defaults, so an unconfigured binding stays
    # byte-for-byte equal to the pre-change binding (see
    # ``RoleBindingsConfig.resolve``).
    prompt_file: str | None = Field(default=None)
    required_skills: tuple[str, ...] = Field(default=())
    optional_skills: tuple[str, ...] = Field(default=())
    goal: str | None = Field(default=None)
    # Explicit inference-provider selection (INFRA-215 Slice A). ``None``
    # (the legacy default for every role) means "no override" -- the
    # runtime's own default provider. Only a runtime in
    # ``_PROVIDER_SELECTABLE_RUNTIMES`` may set this; see
    # ``_validate_provider``. This is selection metadata only, never a
    # credential.
    provider: str | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def _default_capabilities_from_adapter(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if data.get("capabilities"):
            return data
        adapter_capabilities = capabilities_for_runtime(data.get("runtime"))
        if adapter_capabilities is None:
            # Unknown runtime: leave capabilities untouched, the after
            # validator raises a clear "unknown runtime adapter" error.
            return data
        return {**data, "capabilities": adapter_capabilities}

    @model_validator(mode="after")
    def _validate_capabilities(self) -> RoleBinding:
        adapter_capabilities = capabilities_for_runtime(self.runtime)
        if adapter_capabilities is None:
            raise ValueError(
                f"role {self.role!r} binds unknown runtime adapter "
                f"{self.runtime!r}"
            )

        for capability in self.capabilities:
            if capability not in adapter_capabilities:
                raise ValueError(
                    f"runtime {self.runtime!r} does not provide capability "
                    f"{capability!r} declared for role {self.role!r}"
                )

        required = ROLE_REQUIRED_CAPABILITIES[self.role]
        missing = [c for c in required if c not in self.capabilities]
        if missing:
            raise ValueError(
                f"role {self.role!r} requires capability {missing[0]!r}, "
                f"which its binding (runtime {self.runtime!r}) does not "
                "declare"
            )

        return self

    @model_validator(mode="after")
    def _validate_provider(self) -> RoleBinding:
        if self.provider is None:
            return self

        if _PROVIDER_TOKEN.fullmatch(self.provider) is None:
            raise ValueError(
                f"role {self.role!r} provider {self.provider!r} must be "
                "one bounded token (letters, digits, '.', '_', '-', "
                "starting with an alnum)"
            )

        if self.runtime not in _PROVIDER_SELECTABLE_RUNTIMES:
            raise ValueError(
                f"role {self.role!r} binds runtime {self.runtime!r}, "
                "whose provider is fixed by its own authentication; only "
                f"{sorted(_PROVIDER_SELECTABLE_RUNTIMES)!r} runtime(s) "
                "accept an explicit provider"
            )

        return self

    @model_validator(mode="after")
    def _validate_role_inputs(self) -> RoleBinding:
        if self.prompt_file is not None:
            name = self.prompt_file
            if (
                not name.strip()
                or "/" in name
                or "\\" in name
                or name in (".", "..")
            ):
                raise ValueError(
                    f"role {self.role!r} prompt_file must be a relative file "
                    f"name with no path separators or '..': {name!r}"
                )

        for skill in (*self.required_skills, *self.optional_skills):
            if not skill or not skill.strip():
                raise ValueError(
                    f"role {self.role!r} declares a blank skill name"
                )

        if len(set(self.required_skills)) != len(self.required_skills):
            raise ValueError(
                f"role {self.role!r} required_skills contains duplicates"
            )
        if len(set(self.optional_skills)) != len(self.optional_skills):
            raise ValueError(
                f"role {self.role!r} optional_skills contains duplicates"
            )
        overlap = set(self.required_skills) & set(self.optional_skills)
        if overlap:
            raise ValueError(
                f"role {self.role!r} declares skill(s) {sorted(overlap)!r} "
                "as both required and optional"
            )

        return self


class RoleBindingOverride(BaseModel):
    """A partial override of one role's legacy default binding fields."""

    model_config = ConfigDict(extra="forbid")

    runtime: str | None = None
    model: str | None = None
    role_package: str | None = None
    capabilities: tuple[str, ...] | None = None
    max_slices: int | None = Field(default=None, ge=1, le=6)
    # Configurable role inputs (operator item 4): see ``RoleBinding``.
    prompt_file: str | None = None
    required_skills: tuple[str, ...] | None = None
    optional_skills: tuple[str, ...] | None = None
    goal: str | None = None
    provider: str | None = None


class ProjectRoleBindings(BaseModel):
    """Optional per-project overrides for the implementer and merger seats."""

    model_config = ConfigDict(extra="forbid")

    implementer: RoleBindingOverride | None = None
    merger: RoleBindingOverride | None = None


# Legacy defaults: the compatibility facade for the current
# Hermes + Claude Code + Codex deployment.
_LEGACY_DEFAULTS: dict[Role, dict[str, Any]] = {
    "orchestrator": {
        "runtime": "hermes",
        "model": "gpt-5.6-sol",
        "role_package": "portfolio-orchestrator-v1",
        "capabilities": (),
        "max_slices": None,
    },
    "implementer": {
        "runtime": "claude-code",
        "model": "fable",
        "role_package": "project-implementer-v1",
        "capabilities": (),
        "max_slices": 6,
    },
    "merger": {
        "runtime": "codex",
        "model": "gpt-5.6-sol",
        "role_package": "bounded-merger-v1",
        "capabilities": (),
        "max_slices": None,
    },
}

_OVERRIDE_FIELDS = (
    "runtime",
    "model",
    "role_package",
    "capabilities",
    "max_slices",
    "prompt_file",
    "required_skills",
    "optional_skills",
    "goal",
    "provider",
)


def _apply_override(
    default: dict[str, Any], override: RoleBindingOverride | None
) -> dict[str, Any]:
    merged = dict(default)
    if override is not None:
        for field in _OVERRIDE_FIELDS:
            value = getattr(override, field)
            if value is not None:
                merged[field] = value
    return merged


class ProfileOverlay(BaseModel):
    """One instance development profile revision's role inputs (INFRA-282,
    INFRA-513).

    The same override shape the configuration uses, layered ON TOP of the
    loaded configuration by :meth:`RoleBindingsConfig.resolve`: an
    instance-wide override per role, then an explicit per-project override.
    Which fields a revision may actually set is decided by
    ``instance_profiles.validate_profile`` (model-only today); this model
    only carries them, so the one resolver stays the one place precedence
    lives.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    orchestrator: RoleBindingOverride | None = None
    implementer: RoleBindingOverride | None = None
    merger: RoleBindingOverride | None = None
    projects: dict[str, ProjectRoleBindings] = Field(default_factory=dict)


class RoleBindingsConfig(BaseModel):
    """Resolves stable roles to validated runtime/model bindings.

    ``orchestrator`` is a single global override; project seats
    (``implementer``, ``merger``) may each be overridden per project. An
    unknown project resolves exactly to the legacy defaults.
    """

    model_config = ConfigDict(extra="forbid")

    orchestrator: RoleBindingOverride | None = None
    projects: dict[str, ProjectRoleBindings] = Field(default_factory=dict)

    def resolve(
        self,
        project_key: str | None,
        role: str,
        *,
        profile: ProfileOverlay | None = None,
    ) -> RoleBinding:
        """Resolve ``role`` for ``project_key``.

        Precedence (INFRA-282): shared defaults (the legacy defaults, then
        this loaded configuration -- ``roles.yaml`` templates and its
        per-project assignments) -> the instance profile revision's
        role-wide override -> that revision's explicit per-project
        override. ``profile=None`` is exactly the pre-profile resolution.
        """

        if role not in _LEGACY_DEFAULTS:
            raise ValueError(f"unknown role: {role!r}")

        if role == "orchestrator":
            override = self.orchestrator
        else:
            project = self.projects.get(project_key) if project_key else None
            override = getattr(project, role) if project is not None else None

        merged = _apply_override(_LEGACY_DEFAULTS[role], override)
        if profile is not None:
            merged = _apply_override(merged, getattr(profile, role))
            if role != "orchestrator" and project_key:
                project_profile = profile.projects.get(project_key)
                if project_profile is not None:
                    merged = _apply_override(merged, getattr(project_profile, role))
        return RoleBinding(role=role, **merged)

    def validate_all(self) -> None:
        """Resolve every configured project and role, raising the first error."""

        self.resolve(None, "orchestrator")
        for project_key in self.projects:
            self.resolve(project_key, "implementer")
            self.resolve(project_key, "merger")

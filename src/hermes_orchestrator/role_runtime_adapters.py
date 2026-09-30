"""A ``(role_kind, runtime)`` view over the runtime-keyed adapter
registry (INFRA-393 Slice 3, S1: "registry and port").

This module used to own the registry directly (Slice 2): one table
keyed by ``(role_kind, runtime)``. The operator's September 20
correction on this issue moved the registry to be keyed by runtime
alone -- "an adapter for each model/harness regardless of the role
that agent is occupying" -- because a real adapter (Codex, Claude
Code, Hermes) is one thing regardless of which role it is currently
occupying, not a different thing per role. That registry now lives in
``runtime_adapters.py``: :class:`runtime_adapters.RuntimeAdapter`
declares a runtime's capabilities, its per-role identity pins, which
roles it is currently enabled for (``roles_enabled``, a rollout gate),
and the factory that assembles its collaborators per role.

This module is now a thin FAÇADE that rebuilds the exact
``(role_kind, runtime)`` view every existing call site already
consumes, so none of them change shape: :func:`resolve` still takes a
role kind and a runtime and returns a :class:`RoleRuntimeAdapter` with
the same fields (``capabilities``, ``identity_policy``, ``launch``,
``factory_hook``), still raising the same
:class:`RoleRuntimeUnsupported` (now defined in ``runtime_adapters.py``,
re-exported here) for an unsupported pairing.
``role_kind``'s ``IdentityPolicy`` is derived from the underlying
adapter's per-role pin: ``required_provider`` is the adapter's
``provider`` (only when this role actually has a model pin on that
runtime), ``required_model`` is ``adapter.model_pins.get(role_kind)``.
``LaunchPolicy.materializable`` is ``role_kind in
adapter.materializable_roles``; its ``prompt_delivery_mode`` is the
adapter's own delivery mode when materializable, else ``None``.
``factory_hook`` is ``adapter.role_factories.get(role_kind)``.

All seven existing call sites and ``tests/test_role_runtime_adapters.py``
stay green without modification: ``duo_check.py``, ``codex_merger.py``,
``launch_packages.py``, ``merge_flow.py``, ``project_teams.py`` (two
sites), and ``role_bindings.py`` (three sites, via
:func:`capabilities_for_runtime`/:func:`known_runtimes`, also
re-exported here unchanged).

There is no cross-kind ambiguity to caveat any more: the underlying
registry is keyed by runtime directly, so "what capabilities does this
runtime declare" is asked of exactly one adapter, never several
role-kind-scoped copies of the same runtime string.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from hermes_orchestrator import runtime_adapters as _runtime_adapters
from hermes_orchestrator.runtime_adapters import (
    RoleRuntimeUnsupported,
    capabilities_for_runtime,
    known_runtimes,
)

__all__ = [
    "FEATURE_COMBINED_HEAD",
    "FEATURE_PREMERGE_CI_GATE",
    "FEATURE_REVIEWER_FIX",
    "KNOWN_MERGER_FEATURES",
    "IdentityPolicy",
    "LaunchPolicy",
    "RoleRuntimeAdapter",
    "RoleRuntimeUnsupported",
    "capabilities_for_runtime",
    "known_runtimes",
    "registered",
    "resolve",
]

PromptDeliveryMode = Literal["agents_md", "appended_system_prompt"]

# INFRA-579 slice S9: the merger-role parity features a runtime adapter
# may declare. ``reviewer_fix`` is the bounded ACCEPT_WITH_REVIEWER_FIX
# helper (``reviewer_fix.py``, capability ``reviewer-fix``);
# ``combined_head`` is the aggregate-pr combined-head mechanism
# (``aggregate_integration.py``/``merge.py``, capabilities ``aggregate-pr
# stack``/``aggregate-pr finalize``); ``premerge_ci_gate`` is a gate that
# blocks a merge until CI is proven green on the exact pre-merge head --
# not implemented for any runtime on this branch (built in a parallel
# branch). This slice only DECLARES which runtime has which today and
# reports the gap in ``roles validate``; it implements none of them.
FEATURE_REVIEWER_FIX = "reviewer_fix"
FEATURE_COMBINED_HEAD = "combined_head"
FEATURE_PREMERGE_CI_GATE = "premerge_ci_gate"

#: Every known merger parity feature, the full set ``roles validate``
#: compares a resolved merger runtime's declared ``features`` against to
#: report what it lacks.
KNOWN_MERGER_FEATURES: frozenset[str] = frozenset(
    {FEATURE_REVIEWER_FIX, FEATURE_COMBINED_HEAD, FEATURE_PREMERGE_CI_GATE}
)


@dataclass(frozen=True, slots=True)
class IdentityPolicy:
    """Identity constraints a bound role binding must satisfy for this
    adapter. ``None`` imposes no constraint beyond the runtime's own
    default authentication (e.g. Claude Code's own login, Codex's own
    auth) -- see ``role_bindings._PROVIDER_SELECTABLE_RUNTIMES`` for why
    only a narrow set of runtimes ever accepts an explicit provider
    override at all.
    """

    required_provider: str | None = None
    required_model: str | None = None


@dataclass(frozen=True, slots=True)
class LaunchPolicy:
    """Whether this (role kind, runtime) pairing can be materialized as a
    launch package at the ``launch_packages.py`` boundary, and, when it
    can, which prompt-delivery mechanism the materialized package uses:
    ``"agents_md"`` (auto-injected ``AGENTS.md`` in the session's working
    directory) or ``"appended_system_prompt"`` (an explicit
    ``--append-system-prompt-file``-style flag). ``prompt_delivery_mode``
    is ``None`` exactly when ``materializable`` is ``False``.
    """

    materializable: bool
    prompt_delivery_mode: PromptDeliveryMode | None = None


@dataclass(frozen=True, slots=True)
class RoleRuntimeAdapter:
    """One (role kind, runtime) adapter view. Data, not code -- rebuilt
    on every :func:`resolve` from the underlying runtime-keyed
    :class:`runtime_adapters.RuntimeAdapter`, never stored on its own.
    """

    role_kind: str
    runtime: str
    capabilities: tuple[str, ...]
    identity_policy: IdentityPolicy
    launch: LaunchPolicy
    #: Name of the factory function that assembles this adapter's
    #: runtime-specific collaborators for composition (e.g.
    #: ``merge_flow.build_codex_merger_stack``). A name rather than a
    #: direct reference -- this module stays a small, dependency-free
    #: leaf that every other role-runtime call site can import cheaply;
    #: the caller that owns the factory resolves its own name.
    factory_hook: str | None = None
    #: INFRA-579 slice S9: this runtime's declared parity features
    #: (a subset of :data:`KNOWN_MERGER_FEATURES`) -- data the same
    #: underlying ``runtime_adapters.RuntimeAdapter`` carries per runtime,
    #: unfiltered by ``role_kind`` (mirrors how ``capabilities`` is a
    #: per-runtime fact, not a per-role one). Meaningful today only for
    #: the ``merger`` role kind; ``roles validate`` is the one reader.
    features: frozenset[str] = frozenset()


def resolve(role_kind: str, runtime: str) -> RoleRuntimeAdapter:
    """The ``(role_kind, runtime)`` view for the registered runtime
    adapter, or raise.

    Raises :class:`RoleRuntimeUnsupported` when no adapter is
    registered for this exact pairing -- never silently substitutes
    another runtime's adapter. Delegates entirely to
    :func:`runtime_adapters.resolve_role`, which raises the identical
    exception type carrying the identical fields.
    """

    adapter = _runtime_adapters.resolve_role(role_kind, runtime)
    pinned_model = adapter.model_pins.get(role_kind)
    identity_policy = IdentityPolicy(
        required_provider=adapter.provider if pinned_model is not None else None,
        required_model=pinned_model,
    )
    materializable = role_kind in adapter.materializable_roles
    launch = LaunchPolicy(
        materializable=materializable,
        prompt_delivery_mode=adapter.prompt_delivery_mode if materializable else None,
    )
    return RoleRuntimeAdapter(
        role_kind=role_kind,
        runtime=runtime,
        capabilities=adapter.capabilities,
        identity_policy=identity_policy,
        launch=launch,
        factory_hook=adapter.role_factories.get(role_kind),
        features=adapter.features,
    )


@contextmanager
def registered(adapter: RoleRuntimeAdapter) -> Iterator[RoleRuntimeAdapter]:
    """Test seam: register ``adapter`` for the duration of the ``with``
    block, then remove it (or restore whatever was previously
    registered for the same runtime). Production code never calls this
    -- the registry is the fixed, versioned source of truth; only tests
    need a temporary, reversible fourth entry to prove the "config
    flip" story at the validation layer.

    Builds the underlying runtime-keyed adapter this ``(role_kind,
    runtime)`` view implies (one role enabled, that role's pin/factory/
    materializability, nothing else) and registers it through
    :func:`runtime_adapters.registered`; yields the SAME
    ``RoleRuntimeAdapter`` passed in, unchanged.
    """

    underlying = _runtime_adapters.RuntimeAdapter(
        runtime=adapter.runtime,
        capabilities=adapter.capabilities,
        provider=adapter.identity_policy.required_provider,
        prompt_delivery_mode=adapter.launch.prompt_delivery_mode,
        model_pins=(
            {adapter.role_kind: adapter.identity_policy.required_model}
            if adapter.identity_policy.required_model is not None
            else {}
        ),
        roles_enabled=frozenset({adapter.role_kind}),
        role_factories=(
            {adapter.role_kind: adapter.factory_hook}
            if adapter.factory_hook is not None
            else {}
        ),
        materializable_roles=(
            frozenset({adapter.role_kind})
            if adapter.launch.materializable
            else frozenset()
        ),
        features=adapter.features,
    )
    with _runtime_adapters.registered(underlying):
        yield adapter

"""One typed registry of runtime adapters, keyed by runtime (INFRA-393
Slice 3, S1: "registry and port").

The operator's September 20 correction on this issue: an adapter is
per model/harness, not per role. "I'd like to have an adapter for each
model/harness regardless of the role that agent is occupying." One
:class:`RuntimeAdapter` per runtime (``codex``, ``claude-code``,
``hermes``) declares everything that runtime can offer -- its
capabilities, its identity pins (if any) per role, which roles it is
currently rolled out for (``roles_enabled``), which of those roles can
be materialized as a launch package and how a prompt reaches it, and
the name of the factory that assembles its runtime-specific
collaborators for composition, per role. Roles (``orchestrator``,
``implementer``, ``harness``, ``merger``) are thin services over this
one port; what each role REQUIRES (capabilities, its topology lane,
which packet kinds it is dispatched through) lives separately in
:data:`ROLE_REQUIREMENTS`, decoupled from any one runtime.

This is a no-behavior-change migration of Slice 2's
``(role_kind, runtime)``-keyed registry
(``role_runtime_adapters.RoleRuntimeAdapter``/``_REGISTRY``). That
module now becomes a thin façade over this one: :func:`resolve_role`
is the strict, authoritative lookup, and
``role_runtime_adapters.resolve`` rebuilds the exact same
``RoleRuntimeAdapter`` view every existing call site already consumes.
:data:`ROLE_REQUIREMENTS` absorbs both
``role_bindings.ROLE_REQUIRED_CAPABILITIES`` (the three roles
``RoleBinding`` validates) and ``role_topology.KIND_REQUIRED_CAPABILITIES``
(the same three plus ``harness``, which a harness/test lead mirrors the
implementer's capability contract for); both of those module-level
tables become derived aliases of this one, with no change to their
own values.

Registered today, exactly matching current production behavior:
``codex`` (``roles_enabled={"merger"}``, pinned to
``openai``/``gpt-5.6-sol`` for that role, ``merger`` assembled through
``build_codex_merger_stack``, not materializable as a launch package),
``claude-code`` (``roles_enabled={"implementer"}``, no model pin,
materialized through an appended system-prompt file), ``hermes``
(``roles_enabled={"orchestrator"}``, no model pin, materialized
through auto-injected ``AGENTS.md``). ``roles_enabled`` is a rollout
gate, not a pairing table -- enabling a role on a runtime later (once
its factory/launch support exists) is a registry data change here plus
a topology edit, never a new call site.

:func:`resolve_role` is the strict, authoritative lookup: a role and a
runtime resolve to the registered adapter, or the call raises
:class:`RoleRuntimeUnsupported` naming every runtime actually enabled
for that role. :func:`adapter_for`, :func:`known_runtimes`, and
:func:`capabilities_for_runtime` back the more lenient, cross-role
question "is this runtime known/what can it do at all" that
``role_bindings.RoleBinding`` and ``role_topology.load_topology`` have
always asked before checking a specific role's required capabilities
-- unchanged in shape from before this registry existed, and now
simpler to reason about besides: the registry is keyed by runtime
directly, so there is no longer a "does any runtime appear under two
different role kinds" question to answer.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Literal

PromptDeliveryMode = Literal["agents_md", "appended_system_prompt"]


@dataclass(frozen=True, slots=True)
class RoleRequirement:
    """What ANY runtime binding for this role must satisfy, independent
    of which runtime ends up providing it.

    ``required_capabilities`` is the exact set a bound runtime's
    capability list must be a superset of. ``lane_role`` is the
    ``project_cells``/topology lane this role's assignments own
    (mirrors ``role_topology._KIND_LANE_ROLE`` -- restated here, not
    yet wired to replace it; that table stays the single reader for
    now, per this slice's zero-behavior-change scope).
    ``packet_types`` is reserved for the seat-packet routing table
    S2 introduces (``seat_packets.packet_type`` / migration 0128); no
    role is dispatched through that table yet, so every entry is empty
    until S2 assigns real values -- carrying the field now only avoids
    a second breaking change to this shape later.
    """

    required_capabilities: tuple[str, ...]
    lane_role: str
    packet_types: tuple[str, ...] = ()


# Mirrors role_bindings.ROLE_REQUIRED_CAPABILITIES for the three roles it
# already governs (orchestrator, implementer, merger) and extends the
# same contract to harness (role_topology.KIND_REQUIRED_CAPABILITIES):
# a harness/test lead exercises the same structured-control + subagents
# capability contract as the development lead, just on the harness lane
# instead of the development lane.
ROLE_REQUIREMENTS: dict[str, RoleRequirement] = {
    "orchestrator": RoleRequirement(
        required_capabilities=("structured-control",),
        lane_role="orchestrator",
    ),
    "implementer": RoleRequirement(
        required_capabilities=("structured-control", "subagents"),
        lane_role="development",
    ),
    "harness": RoleRequirement(
        required_capabilities=("structured-control", "subagents"),
        lane_role="harness",
    ),
    "merger": RoleRequirement(
        required_capabilities=("structured-control", "git-write", "merge"),
        lane_role="merger",
    ),
}


@dataclass(frozen=True, slots=True)
class RuntimeAdapter:
    """One runtime's adapter descriptor. Data, not code.

    ``provider`` is the single inference provider this runtime's
    pinned roles authenticate through (``None`` when the runtime has no
    pin for any role -- e.g. Claude Code's own login, or Hermes's
    in-process identity). ``model_pins`` names, per role, the exact
    model that role is pinned to on this runtime; a role absent from
    ``model_pins`` has no model constraint here. ``roles_enabled`` is
    the rollout gate: the roles this runtime is CURRENTLY registered to
    serve. ``role_factories`` names, per role, the factory function
    that assembles this runtime's collaborators for that role's
    composition. ``materializable_roles`` is the subset of
    ``roles_enabled`` that can be materialized as a launch package at
    the ``launch_packages.py`` boundary today (the Codex Merger is
    enabled but not materializable -- it is driven through the
    App-Server/desktop-owner machinery instead); ``prompt_delivery_mode``
    is the one mechanism this runtime's materializable roles use to
    receive a prompt, and is meaningless (never consulted) for a role
    outside ``materializable_roles``.

    ``account_provider`` is which ``config/profiles.yaml`` account kind
    (``profiles.ProfileConfig.provider``) a seat of this runtime logs in
    with -- ``claude`` or ``codex`` -- or ``None`` for a runtime that
    never leases a pool account (Hermes). The profile pool seats a lane
    only on accounts of its runtime's ``account_provider``.
    """

    runtime: str
    capabilities: tuple[str, ...]
    provider: str | None
    prompt_delivery_mode: PromptDeliveryMode | None
    model_pins: Mapping[str, str] = field(default_factory=dict)
    roles_enabled: frozenset[str] = field(default_factory=frozenset)
    role_factories: Mapping[str, str] = field(default_factory=dict)
    materializable_roles: frozenset[str] = field(default_factory=frozenset)
    #: INFRA-579 slice S9: this runtime's declared parity features (see
    #: ``role_runtime_adapters.KNOWN_MERGER_FEATURES`` for the full known
    #: set and what each one means) -- a per-runtime fact, exactly like
    #: ``capabilities``, not filtered by which role is asking. Meaningful
    #: today only for the ``merger`` role kind; ``roles validate`` is the
    #: one reader, via the ``role_runtime_adapters`` façade.
    features: frozenset[str] = field(default_factory=frozenset)
    account_provider: str | None = None


class RoleRuntimeUnsupported(Exception):
    """No adapter registered for ``runtime`` serves ``role_kind``, either
    because ``runtime`` is not registered at all or because it is
    registered but does not (yet) enable that role.

    ``registered`` lists every runtime actually enabled for
    ``role_kind`` (never other roles' runtimes), so a refusal message
    is always actionable: "here is what you *can* bind this role to".
    """

    def __init__(
        self, role_kind: str, runtime: str, registered: tuple[str, ...]
    ) -> None:
        self.role_kind = role_kind
        self.runtime = runtime
        self.registered = registered
        super().__init__(
            f"no adapter registered for role kind {role_kind!r} and "
            f"runtime {runtime!r}; registered runtime(s) for "
            f"{role_kind!r}: {list(registered)!r}"
        )


_REGISTRY: dict[str, RuntimeAdapter] = {
    "hermes": RuntimeAdapter(
        runtime="hermes",
        capabilities=("structured-control", "background-turns"),
        provider=None,
        prompt_delivery_mode="agents_md",
        model_pins={},
        roles_enabled=frozenset({"orchestrator"}),
        role_factories={},
        materializable_roles=frozenset({"orchestrator"}),
        account_provider=None,
    ),
    "claude-code": RuntimeAdapter(
        runtime="claude-code",
        capabilities=(
            "structured-control",
            "subagents",
            "interactive-visibility",
            "git-write",
            # INFRA-393 Slice 3: the Claude merger's own required
            # capability (``ROLE_REQUIREMENTS["merger"]``) -- Claude
            # Code already carries ``git-write`` for the implementer
            # role; ``merge`` is the one capability it did not
            # previously declare.
            "merge",
        ),
        provider=None,
        prompt_delivery_mode="appended_system_prompt",
        model_pins={},
        # INFRA-393 Slice 3 (design section (a) item 1): ``merger`` is
        # now rolled out on claude-code -- an interim UNMANAGED seat
        # (design section (d), "Slice 3 versus slice 4"): the Claude
        # reviewer is an ordinary ``claude-launch`` session bound
        # through ``reviewer-seat bind``, not a ``launch_packages.py``
        # materialized package, which is why ``merger`` is deliberately
        # left OUT of ``materializable_roles`` below -- exactly the same
        # shape as Codex's own enabled-but-not-materializable Merger.
        #
        # INFRA-393 "Coordinator on the claude-code runtime": the
        # operator's September 20 correction on this issue ("the
        # coordinator runs as a Claude Code session outside the hermes
        # runtime... Supported form: the orchestrator role on the
        # claude-code runtime adapter") is exactly what closes the
        # "Open risks" item 7 gap noted above -- ``orchestrator`` is now
        # enabled AND materializable: the pane-command composition this
        # slice adds (``orchestrator_workspace.claude_coordinator_pane_
        # command``) drives it through the SAME managed
        # ``OrchestratorWorkspaceLifecycle`` the hermes coordinator
        # uses, never a second launch boundary. No new capability is
        # required: ``ROLE_REQUIREMENTS["orchestrator"]`` asks only for
        # ``structured-control``, which claude-code already declares
        # above. ``background-turns`` (hermes's own capability, for its
        # durable server-side chat session that keeps running with no
        # attached pane) is deliberately NOT added here: a Claude Code
        # coordinator is an ordinary interactive pty-attached pane
        # process like the implementer, with no headless/detached
        # continuation of its own -- claiming ``background-turns``
        # would be untruthful about what this runtime actually
        # provides for this role.
        #
        # INFRA-495: ``merger`` is now materializable too. INFRA-396
        # made the Reviewer a MANAGED seat (``start-lane --lane
        # review`` and the daemon's review-lane recovery launch it
        # through ``CmuxLeadSeater``), so "interim unmanaged" above no
        # longer holds: the managed launch consumes the configured
        # merger package's materialized instructions file exactly like
        # an implementer seat, through the same
        # ``--append-system-prompt-file`` delivery. Leaving it out made
        # every managed Reviewer launch whose cell still carried a
        # merger package binding refuse with
        # ``unsupported_runtime_adapter:claude-code``.
        roles_enabled=frozenset({"implementer", "merger", "orchestrator"}),
        role_factories={"merger": "build_claude_merger_stack"},
        materializable_roles=frozenset({"implementer", "merger", "orchestrator"}),
        # INFRA-579 slice S9: what ``SeatReviewDriver``
        # (``merger_session.py``) plus the shared, runtime-agnostic
        # ``MergerTurnService``/CLI layer give a claude-code Merger seat
        # today. ``"reviewer_fix"`` -- the seat can run
        # ``hermes-orchestrator reviewer-fix`` (``reviewer_fix.py``,
        # capability ``reviewer-fix`` in ``capabilities.py``); nothing in
        # ``reviewer_fix.py`` or ``verdicts.py`` gates it by runtime.
        # ``"combined_head"`` -- the seat can drive the aggregate-pr
        # combined-head flow (``aggregate_integration.py``, ``merge.py``,
        # capabilities ``aggregate-pr stack``/``aggregate-pr finalize``),
        # also ungated by runtime. ``"premerge_ci_gate"`` is absent: no
        # module on this branch gates a merge on pre-merge-head CI (it is
        # being built in a parallel branch).
        features=frozenset({"reviewer_fix", "combined_head"}),
        account_provider="claude",
    ),
    "codex": RuntimeAdapter(
        runtime="codex",
        capabilities=(
            "structured-control",
            "git-write",
            "merge",
            "interactive-visibility",
        ),
        # INFRA-393: the Codex-merger identity pin lives here now, not
        # as a bare module constant -- ``codex_merger.MERGER_MODEL``/
        # ``MERGER_PROVIDER`` and ``project_teams.REVIEWER_REQUIRED_MODEL``/
        # ``REVIEWER_REQUIRED_PROVIDER`` (INFRA-522; formerly
        # ``SOL_MODEL``/``SOL_PROVIDER``) read it (through the
        # ``role_runtime_adapters`` façade) from this one adapter.
        provider="openai",
        # The Codex Merger is not materialized through the
        # ``launch_packages.py`` boundary at all today (it is driven
        # through the App-Server/desktop-owner machinery in
        # ``merge_flow.py`` instead) -- ``prompt_delivery_mode`` is
        # therefore never consulted for it, so it is left ``None``.
        prompt_delivery_mode=None,
        model_pins={"merger": "gpt-5.6-sol"},
        roles_enabled=frozenset({"merger"}),
        role_factories={"merger": "build_codex_merger_stack"},
        materializable_roles=frozenset(),
        # INFRA-579 slice S9: what the codex review path
        # (``MergerSession``/``merge_flow.py``, App-Server RPC driven)
        # plus the same shared, runtime-agnostic ``MergerTurnService``/CLI
        # layer give a codex Merger seat today -- identical to
        # claude-code's ``"reviewer_fix"``/``"combined_head"`` for the
        # same reason: neither ``reviewer_fix.py`` nor
        # ``aggregate_integration.py``/``merge.py`` reads ``runtime`` at
        # all, so both are ordinary CLI commands either seat's shell can
        # run. ``"premerge_ci_gate"`` is absent here too -- not built on
        # this branch for any runtime.
        features=frozenset({"reviewer_fix", "combined_head"}),
        account_provider="codex",
    ),
    # Codex seats (docs/superpowers/specs/2026-09-29-codex-lead-seats-
    # design.md): a MANAGED pane seat running the ``codex`` CLI on a
    # ``provider: codex`` slot, launched by ``CmuxLeadSeater`` through
    # ``codex-seat-exec`` -- distinct from ``codex`` above, which is the
    # desktop App Server merger and stays exactly as it was. It serves
    # the same seat roles ``claude-code`` does: ``subagents`` is Codex's
    # multi-agent tool, whose children fire SubagentStart/SubagentStop
    # into the same ``child-start``/``child-stop`` ledger; ``merger`` is
    # the seat-based Reviewer (``build_claude_merger_stack``'s seat port
    # and durable packets are runtime-neutral). The materialized
    # ``instructions.md`` reaches Codex as the seat profile's
    # ``developer_instructions`` -- the same file an appended system
    # prompt uses, so the delivery mode is the same.
    "codex-cli": RuntimeAdapter(
        runtime="codex-cli",
        capabilities=(
            "structured-control",
            "subagents",
            "interactive-visibility",
            "git-write",
            "merge",
        ),
        provider=None,
        prompt_delivery_mode="appended_system_prompt",
        model_pins={},
        roles_enabled=frozenset({"implementer", "merger"}),
        role_factories={"merger": "build_claude_merger_stack"},
        materializable_roles=frozenset({"implementer", "merger"}),
        # INFRA-579 slice S9: the same seat-based Reviewer stack and
        # runtime-agnostic CLI as claude-code, so the same parity.
        features=frozenset({"reviewer_fix", "combined_head"}),
        account_provider="codex",
    ),
}


def adapter_for(runtime: str) -> RuntimeAdapter | None:
    """The registered adapter for ``runtime``, or ``None`` when no
    adapter is registered for it at all."""

    return _REGISTRY.get(runtime)


def resolve_role(role: str, runtime: str) -> RuntimeAdapter:
    """The registered adapter for ``runtime``, iff ``runtime`` is
    registered AND ``role`` is in its ``roles_enabled`` AND ``role``'s
    required capabilities (:data:`ROLE_REQUIREMENTS`) are a subset of
    the adapter's capabilities. Otherwise raises
    :class:`RoleRuntimeUnsupported` listing every runtime actually
    enabled for ``role`` -- never silently substitutes another
    runtime's adapter.
    """

    adapter = _REGISTRY.get(runtime)
    requirement = ROLE_REQUIREMENTS.get(role)
    supported = (
        adapter is not None
        and requirement is not None
        and role in adapter.roles_enabled
        and set(requirement.required_capabilities) <= set(adapter.capabilities)
    )
    if not supported:
        registered = tuple(
            sorted(
                rt
                for rt, candidate in _REGISTRY.items()
                if role in candidate.roles_enabled
            )
        )
        raise RoleRuntimeUnsupported(role, runtime, registered)
    assert adapter is not None  # narrows for type checkers; `supported` proved it
    return adapter


def account_provider_for_runtime(runtime: str) -> str | None:
    """The ``config/profiles.yaml`` provider a ``runtime`` seat logs in
    with, or ``None`` when the runtime is unregistered or never leases a
    pool account."""

    adapter = _REGISTRY.get(runtime)
    return adapter.account_provider if adapter is not None else None


def known_runtimes() -> frozenset[str]:
    """Every runtime registered, regardless of which roles it enables."""

    return frozenset(_REGISTRY)


def capabilities_for_runtime(runtime: str) -> tuple[str, ...] | None:
    """The capability set the adapter registered for ``runtime``
    declares, or ``None`` when no adapter is registered for ``runtime``
    at all.
    """

    adapter = _REGISTRY.get(runtime)
    return adapter.capabilities if adapter is not None else None


@contextmanager
def registered(adapter: RuntimeAdapter) -> Iterator[RuntimeAdapter]:
    """Test seam: register ``adapter`` for the duration of the ``with``
    block, then remove it (or restore whatever was previously
    registered for the same runtime). Production code never calls this
    -- the registry above is the fixed, versioned source of truth; only
    tests need a temporary, reversible extra entry to prove the "config
    flip"/"one adapter, any role" story at the validation layer.
    """

    previous = _REGISTRY.get(adapter.runtime)
    _REGISTRY[adapter.runtime] = adapter
    try:
        yield adapter
    finally:
        if previous is None:
            _REGISTRY.pop(adapter.runtime, None)
        else:
            _REGISTRY[adapter.runtime] = previous

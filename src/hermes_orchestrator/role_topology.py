"""Desired Harness development topology: role templates and assignments.

INFRA-254 ("Define Harness development topology in roles.yaml"). Today's
neutral role bindings (``role_bindings.RoleBindingsConfig``) resolve exactly
three durable authority contracts -- ``orchestrator``, ``implementer``,
``merger`` -- to a runtime/model/role-package triple, per the compatibility
facade described in
``docs/superpowers/specs/2026-09-06-role-runtime-experimentation-design.md``.
That facade answers "what does role X run as today"; it has no place to
declare the *topology* itself: which templates exist, which project each
applies to, whether a role is required or optional, what its concurrency
and visibility posture is, how it is woken, and what exclusive resources it
claims. This module is that dedicated, versioned, declarative source.

A :class:`DesiredTopology` is loaded from YAML (:func:`load_topology`,
fail-closed with every diagnostic reported together -- never one at a
time), or derived from today's hard-coded defaults for a byte-for-byte
migration path (:func:`topology_from_legacy_defaults`). Either way, the
topology adapts back into the existing :class:`~hermes_orchestrator.
role_bindings.RoleBindingsConfig` (:func:`to_role_bindings`) so runtime
behavior keeps flowing through today's resolver -- this module changes
*only* how the topology is declared and validated, never how a resolved
role actually runs.

Credentials and mutable session ids never belong in this YAML: every value
is scanned and refused if it looks like a secret key or a bare hex/UUID
token (see ``_scan_for_secrets``). What actually executed is proven
elsewhere, by runtime tables such as ``cmux_surface_bindings``,
``work_claims``/``worker_bindings``, ``seat_package_bindings``/
``role_package_snapshots``, ``reviewer_channels``, ``runtime_activations``,
and ``profile_capacity_observations`` -- see
``docs/operations/roles-topology.md`` for the desired-vs-observed model.

INFRA-270: each :class:`RoleTemplate` also declares the assignment
kinds (``assignment_kinds`` module) its package is authorized to run
-- ``authorized_assignment_kinds``/``role_package_for_lane`` resolve
that per project/lane so a harness-lane package can be refused a
product-implementation follow-up it was never authorized for.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from hermes_orchestrator.assignment_kinds import (
    HARNESS_VALIDATION,
    PRODUCT_IMPLEMENTATION,
    validate_assignment_kind,
)
from hermes_orchestrator.profiles import AccountRequirement
from hermes_orchestrator.role_bindings import (
    ProjectRoleBindings,
    RoleBindingOverride,
    RoleBindingsConfig,
)
from hermes_orchestrator.role_runtime_adapters import (
    capabilities_for_runtime,
)
from hermes_orchestrator.role_runtime_adapters import (
    known_runtimes as _adapter_known_runtimes,
)
from hermes_orchestrator.runtime_adapters import ROLE_REQUIREMENTS as _ROLE_REQUIREMENTS
from hermes_orchestrator.runtime_adapters import account_provider_for_runtime

TOPOLOGY_VERSION = 2

ROLE_KINDS = ("orchestrator", "implementer", "harness", "merger")

WAKE_ROUTES = ("command", "orchestrator-surface", "channel", "none")

# The four lanes a role assignment can own. Exactly one lane_role value
# corresponds to each role kind (see ``_KIND_LANE_ROLE``); a mismatch
# between a template's kind and an assignment's declared lane_role is a
# validation error, not silently reconciled.
LANE_ROLES = ("development", "harness", "merger", "orchestrator")

_KIND_LANE_ROLE: dict[str, str] = {
    "orchestrator": "orchestrator",
    "implementer": "development",
    "harness": "harness",
    "merger": "merger",
}

# INFRA-270: a template's default authorized assignment kinds, keyed
# by its ``kind``, when its YAML omits an explicit ``assignment_kinds``
# list. Every other kind (orchestrator, merger) defaults to ``()`` --
# neither ever receives a lane_role='harness' follow-up gate.
_DEFAULT_ASSIGNMENT_KINDS_BY_KIND: dict[str, tuple[str, ...]] = {
    "implementer": (PRODUCT_IMPLEMENTATION,),
    "harness": (HARNESS_VALIDATION,),
}

# Per-project kinds that MUST be present somewhere in the topology's
# assignments. ``harness`` is deliberately absent -- a project omitting
# the optional harness/test lead role is fine.
_REQUIRED_PROJECT_KINDS = ("implementer", "merger")

# Kinds a top-level ``defaults:`` mapping may name (INFRA-254 production
# correction). ``implementer``/``merger`` fill a *required* gap -- a
# project in ``known_projects`` with no explicit assignment for that kind
# is completed by deriving one from the named default template, instead
# of failing closed. ``harness`` fills the same gap for the optional
# harness lane (a project with neither an explicit harness assignment nor
# a harness default simply has no harness lane -- that stays fine).
_DEFAULTABLE_KINDS = ("implementer", "merger", "harness")

# Derived alias (INFRA-393): the single source of truth is
# ``runtime_adapters.ROLE_REQUIREMENTS``, which also backs
# ``role_bindings.ROLE_REQUIRED_CAPABILITIES`` for the three kinds that
# table already governs. Mirrors it exactly for those three, and
# extends the same contract to ``harness``: a harness/test lead
# exercises the same structured-control + subagents capability
# contract as the development lead, just on the harness lane instead of
# the development lane (it "mirrors the implementer" per the INFRA-254
# migration note).
KIND_REQUIRED_CAPABILITIES: dict[str, tuple[str, ...]] = {
    kind: _ROLE_REQUIREMENTS[kind].required_capabilities for kind in ROLE_KINDS
}

_PROFILE_CONSTRAINT_PATTERN = re.compile(r"^[a-z][a-z0-9-]*\*?$")

# INFRA-287: a Coordinator workspace ``name``/``session_name`` rides the
# exact same bounded-token grammar as ``config._SESSION_NAME`` and
# ``orchestrator_workspace._NAME`` -- duplicated locally (rather than
# imported from ``config.py``) because ``config.py`` itself imports this
# module, and importing ``config.py`` back here would be circular.
_WORKSPACE_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CONTROL_CHAR_PATTERN = re.compile(r"[\x00-\x1f\x7f]")
_WORKSPACE_FIELDS = ("name", "session_name", "title")
# INFRA-393: an exact profile alias (``profiles.ProfileRegistry``'s own
# ``_ALIAS_PATTERN``) -- deliberately never accepts a trailing ``*``
# glob the way ``_PROFILE_CONSTRAINT_PATTERN`` does, since
# ``RoleTemplate.profile`` is resolved directly (no lease/selection
# step exists for the orchestrator lane -- see the field's docstring).
_ALIAS_LIKE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# Secret/session-id refusal (config.py's ``_reject_secret_like_keys``
# duplicated in spirit, extended to also refuse bare secret-shaped
# *values* -- a topology YAML has no legitimate reason to carry a raw
# hex/UUID token under any key name).
_SECRET_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "api_key",
    "credential",
    "session_id",
)
_HEX32_PATTERN = re.compile(r"^[0-9a-fA-F]{32,}$")
_UUID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


@dataclass(frozen=True, slots=True)
class WorkspaceIdentity:
    """The configured Coordinator workspace identity (INFRA-287).

    Declared on an ``orchestrator``-kind :class:`RoleTemplate` via its
    ``workspace:`` mapping. Both launch boundaries -- the daemon
    (``runtime.open_runtime``) and the manual ``orchestrator-workspace
    ensure|smoke`` CLI command -- resolve this SAME identity through
    ``coordinator_identity.resolve_coordinator_identity`` rather than
    deriving it independently, so they can never silently diverge.
    """

    name: str
    session_name: str
    title: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RoleTemplate:
    """A named, reusable role definition: purpose, runtime, and posture.

    ``profile_constraint`` is selection metadata only -- a ``max-*`` glob
    or an exact profile alias -- never a credential or config_dir path.
    ``claims`` are resource-claim tags (for example ``"tsc"`` or
    ``"cmux:workspace"``); a claim prefixed ``exclusive:`` may be held by
    at most one *required* assignment per project at a time.
    """

    name: str
    kind: str
    purpose: str
    runtime: str
    model: str
    role_package: str
    provider: str | None = None
    model_tier: str | None = None
    profile_constraint: str | None = None
    max_children: int | None = None
    max_slices: int | None = None
    visible_panel: bool = False
    policy_ref: str | None = None
    prompt_file: str | None = None
    required_skills: tuple[str, ...] = ()
    optional_skills: tuple[str, ...] = ()
    goal: str | None = None
    wake_route: str = "none"
    claims: tuple[str, ...] = ()
    # INFRA-270: assignment kinds (``assignment_kinds.ASSIGNMENT_KINDS``)
    # this template's package is authorized to run. Defaulted by kind
    # (see ``_DEFAULT_ASSIGNMENT_KINDS_BY_KIND``) when the source YAML
    # omits an explicit list; a bare ``RoleTemplate(...)`` constructed
    # directly (not through :func:`load_topology`) gets ``()`` unless
    # the caller passes it explicitly.
    assignment_kinds: tuple[str, ...] = ()
    # INFRA-287: the configured Coordinator workspace identity, valid
    # only on a ``kind: orchestrator`` template. ``None`` (every other
    # kind, and an orchestrator template with no ``workspace:`` block)
    # means the daemon and the manual CLI boundary both fall back to
    # today's legacy defaults via
    # ``coordinator_identity.resolve_coordinator_identity``.
    workspace: WorkspaceIdentity | None = None
    # INFRA-393 "Coordinator on the claude-code runtime": valid only on
    # a ``kind: orchestrator`` template. ``False`` (the default, and
    # every non-orchestrator kind) never extends a pane command with
    # ``--dangerously-skip-permissions`` -- unlike a classic
    # implementer/harness/merger seat (which always carries that flag,
    # INFRA-197), a Claude Code Coordinator pane is opted in
    # EXPLICITLY, template by template, because it drives the
    # launcher's own supported intents rather than an ordinary
    # sandboxed coding session.
    unattended: bool = False
    # INFRA-393: valid only on a ``kind: orchestrator`` template. The
    # EXACT profile alias (never a ``profile_constraint``-style glob --
    # see the module docstring on ``lane_role``'s CHECK constraint
    # below) whose CLAUDE_CONFIG_DIR a claude-code-runtime Coordinator
    # pane launches under, resolved directly through the existing
    # ``ProfileRegistry`` with NO lease/reservation row: the
    # ``profile_leases``/``project_cells`` lane_role CHECK constraint
    # (``0054``/``0055``) admits only ``'development'``/``'harness'``
    # today, and this slice deliberately does not widen that schema --
    # see ``docs/operations/role-runtime-switch.md`` for the follow-up
    # that would let an orchestrator assignment participate in dynamic
    # profile leasing under a ``lane_role='orchestrator'`` row instead
    # of this static pin. Required (no default) for any
    # ``kind: orchestrator`` template naming ``runtime: claude-code``;
    # ``None`` for every other kind and for a hermes-runtime
    # orchestrator, which has no CLAUDE_CONFIG_DIR to resolve at all.
    profile: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RoleAssignment:
    """One project's (or the global) binding of a role template to a lane.

    ``derived`` is ``True`` exactly when this assignment was NOT written
    explicitly in the source YAML's ``assignments:`` list, but instead
    completed from the top-level ``defaults:`` mapping because the
    project had no explicit assignment for this kind (INFRA-254
    production correction -- completeness by derivation). ``roles
    status``/docs surface it so an operator can tell a declared
    assignment from a filled-in one at a glance.
    """

    project_key: str | None
    role: str
    kind: str
    required: bool
    lane_role: str
    derived: bool = False
    # INFRA-393 "Coordinator on the claude-code runtime": valid only on
    # an assignment whose ``kind`` is ``orchestrator``. ``True`` (the
    # default, and every non-orchestrator assignment) is today's
    # behavior unchanged -- the daemon composes one
    # ``OrchestratorWorkspaceOwner`` and ``ensure()``/the owner's tick
    # create/adopt/respawn it. An explicit ``managed: false`` is the
    # supported way to take the workspace out of the daemon's
    # ownership immediately:
    # the daemon composes NO ``OrchestratorWorkspaceOwner`` at all for
    # this role (never creates, adopts, or respawns any pane), and
    # ``roles status`` reports the slot ``unmanaged`` instead of
    # walking its evidence chain -- see ``role_reconcile.
    # reconcile_roles``. This is the interim path: an operator-launched
    # Coordinator session runs entirely outside this lifecycle.
    #
    # INFRA-395 correction 5688ee45, packet 3: "retire" here means the
    # daemon lets go, and nothing more. With ``managed: false`` the
    # daemon performs ZERO workspace writes -- it closes nothing,
    # changes no binding, and writes no event, at startup or on any
    # tick -- so an out-of-band Coordinator living in the still-bound
    # workspace survives the flip. An operator who wants that old
    # workspace gone closes it deliberately, through the existing
    # ``OrchestratorWorkspaceLifecycle.close()`` path, while the role
    # is still managed (see docs/operations/role-runtime-switch.md).
    managed: bool = True
    # INFRA-395 (critique I2): valid only together with ``managed:
    # false``. The session identity of the operator-launched interim
    # Coordinator -- the exact token it was started under (``claude
    # --name <session>``). With no daemon-owned lifecycle and no active
    # binding left to prove an owner from, THIS configured identity is
    # what the ``hermes-command`` instruction intents
    # (``pending_instructions``/``fetch_instruction``/
    # ``instruction_disposition``) and the Photon gateway's instruction
    # intake resolve the Orchestrator consumer from. ``None`` (omitted)
    # leaves the instruction inbox refusing, typed, for an unmanaged
    # role.
    session: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class DesiredTopology:
    """A fully validated, versioned Harness development topology."""

    version: int
    templates: dict[str, RoleTemplate]
    assignments: tuple[RoleAssignment, ...]
    # The ``defaults:`` mapping this topology was loaded with (kind ->
    # template name), if any. Carried on the topology so
    # ``render_topology_yaml`` can round-trip it and so a derived
    # assignment need not be written out explicitly -- see
    # ``render_topology_yaml`` for the rendering choice this backs.
    defaults: dict[str, str] = field(default_factory=dict)

    def for_project(self, project_key: str) -> tuple[RoleAssignment, ...]:
        """Assignments explicitly scoped to ``project_key`` (never global)."""

        return tuple(a for a in self.assignments if a.project_key == project_key)

    def global_roles(self) -> tuple[RoleAssignment, ...]:
        """Assignments with no project scope (the orchestrator lane)."""

        return tuple(a for a in self.assignments if a.project_key is None)

    def orchestrator_assignment(self) -> RoleAssignment | None:
        """The one global ``orchestrator``-kind assignment, if any."""

        for assignment in self.global_roles():
            if assignment.kind == "orchestrator":
                return assignment
        return None

    def as_dict(self) -> dict[str, Any]:
        """The same shape :func:`render_topology_yaml` serializes.

        Derived assignments (``RoleAssignment.derived``) are omitted from
        the rendered ``assignments:`` list -- along with the ``defaults:``
        mapping that produced them, they round-trip through
        :func:`load_topology` back into the same derived assignments, so
        rendering them out explicitly as well would be redundant (and
        would flip their ``derived`` flag to ``False`` on reload).
        """

        data: dict[str, Any] = {
            "version": self.version,
            "templates": {
                name: _template_to_dict(self.templates[name])
                for name in sorted(self.templates)
            },
        }
        if self.defaults:
            data["defaults"] = dict(self.defaults)
        data["assignments"] = [
            _assignment_to_dict(a) for a in self.assignments if not a.derived
        ]
        return data

    def _template_for_lane(
        self, project_key: str, lane_role: str
    ) -> RoleTemplate | None:
        """The template resolved for one project's lane, if any.

        INFRA-270. ``for_project`` already includes assignments
        completed from ``defaults:`` (e.g. the harness lane's default
        template), so this needs no separate defaults-resolution path.
        """

        for assignment in self.for_project(project_key):
            if assignment.lane_role == lane_role:
                return self.templates.get(assignment.role)
        return None

    def authorized_assignment_kinds(
        self, project_key: str, lane_role: str
    ) -> tuple[str, ...]:
        """Assignment kinds the project's lane template authorizes.

        INFRA-270. Never raises for a project with no assignment on
        this lane (e.g. no harness lead at all) -- returns ``()``.
        """

        template = self._template_for_lane(project_key, lane_role)
        if template is None:
            return ()
        return template.assignment_kinds

    def role_package_for_lane(
        self, project_key: str, lane_role: str
    ) -> str | None:
        """The resolved template's role-package id, for refusal messages.

        INFRA-270. ``None`` when the lane has no resolved template.
        """

        template = self._template_for_lane(project_key, lane_role)
        if template is None:
            return None
        return template.role_package

    def profile_constraint_for_lane(
        self, project_key: str, lane_role: str
    ) -> str | None:
        """The resolved template's ``profile_constraint`` glob, if any.

        INFRA-579. ``None`` when the lane has no resolved template, or
        when its template declares no ``profile_constraint`` -- both
        mean "any healthy profile is admissible", exactly as before this
        method existed. Consulted by the profile pool's choosers
        (``ProfilePool.acquire``/``reserve_replacement``) so a lane
        template that pins its lead to e.g. ``max-d`` (or a ``max-*``
        glob) is never leased a non-matching alias.
        """

        template = self._template_for_lane(project_key, lane_role)
        if template is None:
            return None
        return template.profile_constraint


class TopologyError(ValueError):
    """Fail-closed topology validation: every problem, reported together."""

    def __init__(self, diagnostics: Sequence[str]) -> None:
        self.diagnostics: tuple[str, ...] = tuple(diagnostics)
        super().__init__(
            f"{len(self.diagnostics)} topology validation "
            f"error(s): {'; '.join(self.diagnostics)}"
        )


def _looks_like_secret_value(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return bool(_HEX32_PATTERN.fullmatch(value) or _UUID_PATTERN.fullmatch(value))


def _scan_for_secrets(value: Any, location: str, diagnostics: list[str]) -> None:
    if isinstance(value, dict):
        for raw_key, child in value.items():
            key = str(raw_key).lower().replace("-", "_")
            child_location = f"{location}.{raw_key}"
            if any(part in key for part in _SECRET_KEY_PARTS):
                diagnostics.append(
                    f"{child_location}: secret-like key is not allowed in a "
                    "role topology file"
                )
            _scan_for_secrets(child, child_location, diagnostics)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _scan_for_secrets(child, f"{location}[{index}]", diagnostics)
    elif _looks_like_secret_value(value):
        diagnostics.append(
            f"{location}: value looks like a secret or session id and is "
            "not allowed in a role topology file"
        )


def _detect_cycles(graph: dict[str, tuple[str, ...]]) -> list[str]:
    """Depth-first cycle detection over a ``depends_on`` template graph."""

    diagnostics: list[str] = []
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = dict.fromkeys(graph, WHITE)
    reported: set[str] = set()

    def visit(node: str, stack: list[str]) -> None:
        color[node] = GRAY
        stack.append(node)
        for dep in graph.get(node, ()):
            if dep not in graph:
                continue
            if color.get(dep, WHITE) == GRAY:
                cycle_start = stack.index(dep)
                cycle = (*stack[cycle_start:], dep)
                key = "->".join(cycle)
                if key not in reported:
                    reported.add(key)
                    diagnostics.append(
                        f"templates: dependency cycle detected: "
                        f"{' -> '.join(cycle)}"
                    )
            elif color.get(dep, WHITE) == WHITE:
                visit(dep, stack)
        stack.pop()
        color[node] = BLACK

    for node in list(graph):
        if color[node] == WHITE:
            visit(node, [])
    return diagnostics


def _read_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        loaded = yaml.safe_load(stream)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise TopologyError((f"{path}: document root must be a mapping",))
    return loaded


def load_topology(
    path: Path,
    *,
    known_projects: Sequence[str],
    known_profiles: Sequence[str],
    known_tiers: Sequence[str],
    known_packages: Sequence[str] | None,
    known_policies: Sequence[str],
) -> DesiredTopology:
    """Load and fail-closed validate a role topology YAML file.

    Every diagnostic found is collected and raised together as one
    :class:`TopologyError` -- never one problem at a time. On success,
    returns a fully cross-referenced :class:`DesiredTopology`.

    A top-level ``defaults:`` mapping (``{implementer: <template>,
    merger: <template>, harness: <template>}``, all optional) completes
    ``known_projects`` that have no explicit assignment for a kind it
    names: implementer/merger gaps are filled with a ``derived=True``
    :class:`RoleAssignment` instead of failing closed with a
    "missing required role kind" diagnostic (still raised when no default
    names that kind); an unassigned optional harness lane is completed
    the same way when a harness default exists, and simply stays absent
    otherwise (never diagnosed either way).
    """

    document = _read_yaml(path)
    diagnostics: list[str] = []
    _scan_for_secrets(document, "topology", diagnostics)

    version = document.get("version")
    if version != TOPOLOGY_VERSION:
        diagnostics.append(
            f"version: unsupported topology version {version!r}; expected "
            f"{TOPOLOGY_VERSION}"
        )

    raw_templates = document.get("templates", {})
    if not isinstance(raw_templates, dict):
        diagnostics.append("templates: must be a mapping")
        raw_templates = {}

    known_runtimes = set(_adapter_known_runtimes())
    known_project_set = set(known_projects)
    known_profile_set = set(known_profiles)
    known_tier_set = set(known_tiers)
    known_policy_set = set(known_policies)
    known_package_set = set(known_packages) if known_packages is not None else None

    templates: dict[str, RoleTemplate] = {}
    depends_on_map: dict[str, tuple[str, ...]] = {}

    for name, raw in raw_templates.items():
        path_prefix = f"templates.{name}"
        if not isinstance(raw, dict):
            diagnostics.append(f"{path_prefix}: must be a mapping")
            continue

        kind = raw.get("kind")
        if kind not in ROLE_KINDS:
            diagnostics.append(
                f"{path_prefix}.kind: unknown kind {kind!r}; expected one "
                f"of {ROLE_KINDS}"
            )

        runtime = raw.get("runtime")
        if runtime not in known_runtimes:
            diagnostics.append(
                f"{path_prefix}.runtime: unknown runtime adapter {runtime!r}"
            )
        elif kind in KIND_REQUIRED_CAPABILITIES:
            adapter_capabilities = capabilities_for_runtime(runtime) or ()
            missing = [
                capability
                for capability in KIND_REQUIRED_CAPABILITIES[kind]
                if capability not in adapter_capabilities
            ]
            if missing:
                diagnostics.append(
                    f"{path_prefix}.runtime: runtime {runtime!r} does not "
                    f"provide capability {missing[0]!r} required by kind "
                    f"{kind!r}"
                )

        provider = raw.get("provider")
        if provider is not None and runtime != "hermes":
            diagnostics.append(
                f"{path_prefix}.provider: provider {provider!r} is only "
                f"valid for runtime 'hermes' (got runtime {runtime!r})"
            )

        model_tier = raw.get("model_tier")
        if model_tier is not None and model_tier not in known_tier_set:
            diagnostics.append(
                f"{path_prefix}.model_tier: unknown model tier {model_tier!r}"
            )

        profile_constraint = raw.get("profile_constraint")
        if profile_constraint is not None:
            if not isinstance(
                profile_constraint, str
            ) or not _PROFILE_CONSTRAINT_PATTERN.fullmatch(profile_constraint):
                diagnostics.append(
                    f"{path_prefix}.profile_constraint: invalid profile "
                    f"constraint {profile_constraint!r}"
                )
            elif (
                not profile_constraint.endswith("*")
                and profile_constraint not in known_profile_set
            ):
                diagnostics.append(
                    f"{path_prefix}.profile_constraint: unknown profile "
                    f"{profile_constraint!r}"
                )

        role_package = raw.get("role_package")
        if not role_package:
            diagnostics.append(f"{path_prefix}.role_package: role_package is required")
        elif known_package_set is not None and role_package not in known_package_set:
            diagnostics.append(
                f"{path_prefix}.role_package: unknown role package "
                f"{role_package!r}"
            )

        policy_ref = raw.get("policy_ref")
        if policy_ref is not None and policy_ref not in known_policy_set:
            diagnostics.append(
                f"{path_prefix}.policy_ref: unknown policy {policy_ref!r}"
            )

        wake_route = raw.get("wake_route", "none")
        if wake_route not in WAKE_ROUTES:
            diagnostics.append(
                f"{path_prefix}.wake_route: unsupported wake route "
                f"{wake_route!r}; expected one of {WAKE_ROUTES}"
            )
        elif wake_route == "orchestrator-surface" and kind != "orchestrator":
            diagnostics.append(
                f"{path_prefix}.wake_route: 'orchestrator-surface' is only "
                f"valid for kind 'orchestrator' (got kind {kind!r})"
            )

        depends_on_raw = raw.get("depends_on")
        if depends_on_raw is None:
            depends_on_raw = []
        elif not isinstance(depends_on_raw, list):
            diagnostics.append(f"{path_prefix}.depends_on: must be a list")
            depends_on_raw = []
        depends_on_map[name] = tuple(depends_on_raw)

        # INFRA-270: an explicit ``assignment_kinds`` list is validated
        # entry-by-entry; an omitted list is defaulted purely from the
        # template's ``kind`` (implementer -> product_implementation,
        # harness -> harness_validation, every other kind -> nothing).
        raw_assignment_kinds = raw.get("assignment_kinds")
        if raw_assignment_kinds is None:
            resolved_assignment_kinds: tuple[str, ...] = (
                _DEFAULT_ASSIGNMENT_KINDS_BY_KIND.get(kind, ())
            )
        elif not isinstance(raw_assignment_kinds, list):
            diagnostics.append(f"{path_prefix}.assignment_kinds: must be a list")
            resolved_assignment_kinds = ()
        else:
            valid_kinds: list[str] = []
            for entry in raw_assignment_kinds:
                try:
                    valid_kinds.append(validate_assignment_kind(entry))
                except ValueError:
                    diagnostics.append(
                        f"{path_prefix}.assignment_kinds: unknown "
                        f"assignment kind {entry!r}"
                    )
            resolved_assignment_kinds = tuple(valid_kinds)

        # INFRA-287: an optional ``workspace:`` mapping, valid only on
        # a ``kind: orchestrator`` template -- the configured
        # Coordinator workspace identity both launch boundaries resolve
        # through ``coordinator_identity.resolve_coordinator_identity``.
        workspace: WorkspaceIdentity | None = None
        if "workspace" in raw:
            # A genuinely absent key means "no configured identity" and
            # falls through to the legacy defaults below. Any key that
            # IS present -- including an explicit ``null`` -- must be
            # validated: distinguishing key absence from an explicit
            # null is exactly what INFRA-287's correction requires, so
            # this branches on ``"workspace" in raw`` rather than on
            # ``raw.get("workspace") is not None``.
            raw_workspace = raw["workspace"]
            if kind != "orchestrator":
                diagnostics.append(
                    f"{path_prefix}.workspace: only valid for kind "
                    f"'orchestrator' (got kind {kind!r})"
                )
            elif not isinstance(raw_workspace, dict) or not raw_workspace:
                # Explicit ``null``, an empty ``{}`` block, a list, or a
                # bare string are all rejected with the same diagnostic
                # -- none of them can carry the required fields.
                diagnostics.append(
                    f"{path_prefix}.workspace: must be a mapping with "
                    "name, session_name and title"
                )
            else:
                present_keys = set(raw_workspace)
                allowed_keys = set(_WORKSPACE_FIELDS)
                for key in sorted(present_keys - allowed_keys):
                    diagnostics.append(
                        f"{path_prefix}.workspace.{key}: unknown field"
                    )
                missing_keys = sorted(allowed_keys - present_keys)
                for key in missing_keys:
                    diagnostics.append(
                        f"{path_prefix}.workspace.{key}: is required"
                    )
                if not missing_keys:
                    ws_name = raw_workspace["name"]
                    ws_session = raw_workspace["session_name"]
                    ws_title = raw_workspace["title"]
                    ws_valid = True
                    if not isinstance(
                        ws_name, str
                    ) or not _WORKSPACE_TOKEN_PATTERN.fullmatch(ws_name):
                        diagnostics.append(
                            f"{path_prefix}.workspace.name: must be one "
                            f"bounded token, got {ws_name!r}"
                        )
                        ws_valid = False
                    if not isinstance(
                        ws_session, str
                    ) or not _WORKSPACE_TOKEN_PATTERN.fullmatch(ws_session):
                        diagnostics.append(
                            f"{path_prefix}.workspace.session_name: must "
                            f"be one bounded token, got {ws_session!r}"
                        )
                        ws_valid = False
                    if (
                        not isinstance(ws_title, str)
                        or not ws_title
                        or len(ws_title) > 80
                        or ws_title != ws_title.strip()
                        or _CONTROL_CHAR_PATTERN.search(ws_title)
                    ):
                        diagnostics.append(
                            f"{path_prefix}.workspace.title: must be a "
                            "non-empty string of at most 80 characters, "
                            "with no control characters and no leading/"
                            f"trailing whitespace, got {ws_title!r}"
                        )
                        ws_valid = False
                    if ws_valid:
                        workspace = WorkspaceIdentity(
                            name=ws_name,
                            session_name=ws_session,
                            title=ws_title,
                        )

        # INFRA-393 "Coordinator on the claude-code runtime": ``unattended``
        # and ``profile`` are valid ONLY on a ``kind: orchestrator``
        # template -- key PRESENCE (not truthiness/non-``None``-ness)
        # triggers the "wrong kind" check, mirroring ``workspace`` above,
        # so an explicit ``unattended: false``/a present-but-null
        # ``profile`` on any other kind is still diagnosed.
        unattended = False
        if "unattended" in raw:
            raw_unattended = raw["unattended"]
            if kind != "orchestrator":
                diagnostics.append(
                    f"{path_prefix}.unattended: only valid for kind "
                    f"'orchestrator' (got kind {kind!r})"
                )
            elif not isinstance(raw_unattended, bool):
                diagnostics.append(
                    f"{path_prefix}.unattended: must be a boolean, got "
                    f"{raw_unattended!r}"
                )
            else:
                unattended = raw_unattended

        profile = raw.get("profile")
        if "profile" in raw:
            if kind != "orchestrator":
                diagnostics.append(
                    f"{path_prefix}.profile: only valid for kind "
                    f"'orchestrator' (got kind {kind!r})"
                )
            elif not isinstance(profile, str) or not profile:
                diagnostics.append(
                    f"{path_prefix}.profile: must be a non-empty exact "
                    f"profile alias, got {profile!r}"
                )
            elif not _ALIAS_LIKE_PATTERN.fullmatch(profile):
                diagnostics.append(
                    f"{path_prefix}.profile: {profile!r} must be one "
                    "exact profile alias, never a profile_constraint-"
                    "style glob"
                )
            elif profile not in known_profile_set:
                diagnostics.append(
                    f"{path_prefix}.profile: unknown profile {profile!r}"
                )
        if (
            kind == "orchestrator"
            and runtime == "claude-code"
            and not profile
        ):
            diagnostics.append(
                f"{path_prefix}.profile: a claude-code-runtime "
                "orchestrator template must declare an exact "
                "'profile' alias (CLAUDE_CONFIG_DIR has no other "
                "source for this role -- see docs/operations/"
                "role-runtime-switch.md)"
            )

        templates[name] = RoleTemplate(
            name=name,
            kind=str(kind) if kind is not None else "",
            purpose=str(raw.get("purpose") or ""),
            runtime=str(runtime) if runtime is not None else "",
            model=str(raw.get("model") or ""),
            role_package=str(role_package) if role_package else "",
            provider=provider,
            model_tier=model_tier,
            profile_constraint=profile_constraint,
            max_children=raw.get("max_children"),
            max_slices=raw.get("max_slices"),
            visible_panel=bool(raw.get("visible_panel", False)),
            policy_ref=policy_ref,
            prompt_file=raw.get("prompt_file"),
            required_skills=tuple(raw.get("required_skills") or ()),
            optional_skills=tuple(raw.get("optional_skills") or ()),
            goal=raw.get("goal"),
            wake_route=str(wake_route) if wake_route in WAKE_ROUTES else "none",
            claims=tuple(raw.get("claims") or ()),
            assignment_kinds=resolved_assignment_kinds,
            workspace=workspace,
            unattended=unattended,
            profile=profile if isinstance(profile, str) else None,
        )

    for name, deps in depends_on_map.items():
        for dep in deps:
            if dep not in raw_templates:
                diagnostics.append(
                    f"templates.{name}.depends_on: unknown template "
                    f"reference {dep!r}"
                )
    diagnostics.extend(_detect_cycles(depends_on_map))

    # Every template of a required kind (implementer, merger) or structural
    # kinds (orchestrator, harness) must declare visible_panel: true. A
    # Codex merger's user-visible panel is its Codex task; orchestrator,
    # implementer, and harness all have explicit UI surfaces.
    checked_kinds = set(_REQUIRED_PROJECT_KINDS)
    if any(t.kind == "orchestrator" for t in templates.values()):
        checked_kinds.add("orchestrator")
    if any(t.kind == "harness" for t in templates.values()):
        checked_kinds.add("harness")
    for name, template in templates.items():
        if template.kind in checked_kinds and not template.visible_panel:
            msg = (
                f"templates.{name}: role templates must declare "
                f"visible_panel: true (every role holder has a "
                f"user-visible panel; a Codex merger's panel is its Codex task)"
            )
            diagnostics.append(msg)

    raw_defaults = document.get("defaults", {})
    defaults_map: dict[str, str] = {}
    if raw_defaults is None:
        raw_defaults = {}
    if not isinstance(raw_defaults, dict):
        diagnostics.append("defaults: must be a mapping")
        raw_defaults = {}
    for default_kind, default_role in raw_defaults.items():
        path_prefix = f"defaults.{default_kind}"
        if default_kind not in _DEFAULTABLE_KINDS:
            diagnostics.append(
                f"{path_prefix}: unknown default kind {default_kind!r}; "
                f"expected one of {_DEFAULTABLE_KINDS}"
            )
            continue
        if not isinstance(default_role, str) or not default_role:
            diagnostics.append(f"{path_prefix}: must name a template")
            continue
        default_template = templates.get(default_role)
        if default_template is None:
            diagnostics.append(
                f"{path_prefix}: unknown template reference {default_role!r}"
            )
            continue
        if default_template.kind != default_kind:
            diagnostics.append(
                f"{path_prefix}: template {default_role!r} has kind "
                f"{default_template.kind!r}, expected {default_kind!r}"
            )
            continue
        defaults_map[default_kind] = default_role

    raw_assignments = document.get("assignments", [])
    if not isinstance(raw_assignments, list):
        diagnostics.append("assignments: must be a list")
        raw_assignments = []

    assignments: list[RoleAssignment] = []
    ownership_seen: dict[tuple[str | None, str], int] = {}
    exclusive_claims_seen: dict[tuple[str, str], int | str] = {}
    project_kinds_present: dict[str, set[str]] = {p: set() for p in known_project_set}

    for index, raw in enumerate(raw_assignments):
        path_prefix = f"assignments[{index}]"
        if not isinstance(raw, dict):
            diagnostics.append(f"{path_prefix}: must be a mapping")
            continue

        role_name = raw.get("role")
        template = templates.get(role_name) if isinstance(role_name, str) else None
        if template is None:
            diagnostics.append(
                f"{path_prefix}.role: unknown template reference {role_name!r}"
            )
        kind = template.kind if template is not None else None

        project_key = raw.get("project")
        required = bool(raw.get("required", True))
        lane_role = raw.get("lane_role")

        # INFRA-393 "Coordinator on the claude-code runtime": ``managed``
        # is valid only on an assignment whose resolved kind is
        # ``orchestrator`` -- key PRESENCE triggers the "wrong kind"
        # check, mirroring the template-level ``workspace``/
        # ``unattended`` fields.
        managed = True
        if "managed" in raw:
            raw_managed = raw["managed"]
            if kind != "orchestrator":
                diagnostics.append(
                    f"{path_prefix}.managed: only valid for an "
                    f"'orchestrator' assignment (got kind {kind!r})"
                )
            elif not isinstance(raw_managed, bool):
                diagnostics.append(
                    f"{path_prefix}.managed: must be a boolean, got "
                    f"{raw_managed!r}"
                )
            else:
                managed = raw_managed

        # INFRA-395 (critique I2): ``session`` names the unmanaged
        # interim Coordinator; it is meaningless -- and refused -- for a
        # managed role, whose session identity is the workspace's own
        # durable ``session_name``.
        unmanaged_session: str | None = None
        if "session" in raw:
            raw_session = raw["session"]
            if kind != "orchestrator":
                diagnostics.append(
                    f"{path_prefix}.session: only valid for an "
                    f"'orchestrator' assignment (got kind {kind!r})"
                )
            elif managed:
                diagnostics.append(
                    f"{path_prefix}.session: only valid together with "
                    "'managed: false' (a managed orchestrator's session "
                    "is its workspace's own session_name)"
                )
            elif not isinstance(
                raw_session, str
            ) or not _WORKSPACE_TOKEN_PATTERN.fullmatch(raw_session):
                diagnostics.append(
                    f"{path_prefix}.session: must be one bounded token "
                    f"(letters, digits, '.', '_', '-'), got {raw_session!r}"
                )
            else:
                unmanaged_session = raw_session

        if lane_role not in LANE_ROLES:
            diagnostics.append(
                f"{path_prefix}.lane_role: unsupported lane role "
                f"{lane_role!r}; expected one of {LANE_ROLES}"
            )
        elif kind is not None and _KIND_LANE_ROLE.get(kind) != lane_role:
            diagnostics.append(
                f"{path_prefix}.lane_role: kind {kind!r} does not match "
                f"lane_role {lane_role!r}"
            )

        if project_key is None:
            if kind is not None and kind != "orchestrator":
                diagnostics.append(
                    f"{path_prefix}.project: project is required for kind "
                    f"{kind!r}"
                )
        elif project_key not in known_project_set:
            diagnostics.append(
                f"{path_prefix}.project: unknown project {project_key!r}"
            )

        if lane_role in LANE_ROLES:
            ownership_key = (project_key, lane_role)
            if ownership_key in ownership_seen:
                diagnostics.append(
                    f"{path_prefix}.lane_role: duplicate ownership of "
                    f"project={project_key!r} lane_role={lane_role!r}, "
                    f"already claimed by assignments[{ownership_seen[ownership_key]}]"
                )
            else:
                ownership_seen[ownership_key] = index

        # Presence here is keyed on the KIND being explicitly declared for
        # the project at all -- not on that assignment's own ``required``
        # flag. "Required kind" (below) names implementer/merger as a
        # *class* of kind that must resolve somewhere; an explicit
        # assignment of that kind, required or not, means the project
        # does not need a derived default filled in for it.
        if (
            template is not None
            and isinstance(project_key, str)
            and project_key in project_kinds_present
        ):
            project_kinds_present[project_key].add(kind or "")

        if template is not None and required and isinstance(project_key, str):
            for claim in template.claims:
                if claim.startswith("exclusive:"):
                    claim_key = (project_key, claim)
                    if claim_key in exclusive_claims_seen:
                        diagnostics.append(
                            f"{path_prefix}.claims: exclusive claim "
                            f"{claim!r} on project {project_key!r} "
                            "conflicts with assignments"
                            f"[{exclusive_claims_seen[claim_key]}]"
                        )
                    else:
                        exclusive_claims_seen[claim_key] = index

        assignments.append(
            RoleAssignment(
                project_key=project_key if isinstance(project_key, str) else None,
                role=role_name if isinstance(role_name, str) else "",
                kind=kind or "",
                required=required,
                lane_role=lane_role if lane_role in LANE_ROLES else "",
                managed=managed,
                session=unmanaged_session,
            )
        )

    # Completeness by derivation (INFRA-254 production correction): a
    # project with no explicit assignment for a required kind is filled
    # in from ``defaults`` rather than failing closed, PROVIDED a default
    # names that kind. The optional harness lane is completed the same
    # way when a harness default exists -- never diagnosed when it does
    # not, since harness stays optional either way.
    derived: list[RoleAssignment] = []
    for project in sorted(project_kinds_present):
        kinds_present = project_kinds_present[project]
        for required_kind in _REQUIRED_PROJECT_KINDS:
            if required_kind in kinds_present:
                continue
            default_role = defaults_map.get(required_kind)
            if default_role is None:
                diagnostics.append(
                    f"assignments: project {project!r} is missing required "
                    f"role kind {required_kind!r}"
                )
                continue
            derived.append(
                RoleAssignment(
                    project_key=project,
                    role=default_role,
                    kind=required_kind,
                    required=True,
                    lane_role=_KIND_LANE_ROLE[required_kind],
                    derived=True,
                )
            )
        if "harness" not in kinds_present:
            harness_default = defaults_map.get("harness")
            if harness_default is not None:
                derived.append(
                    RoleAssignment(
                        project_key=project,
                        role=harness_default,
                        kind="harness",
                        required=False,
                        lane_role=_KIND_LANE_ROLE["harness"],
                        derived=True,
                    )
                )

    for assignment in derived:
        template = templates[assignment.role]
        for claim in template.claims:
            if claim.startswith("exclusive:"):
                claim_key = (assignment.project_key, claim)
                if claim_key in exclusive_claims_seen:
                    diagnostics.append(
                        f"defaults.{assignment.kind}: exclusive claim "
                        f"{claim!r} on project {assignment.project_key!r} "
                        "conflicts with assignments"
                        f"[{exclusive_claims_seen[claim_key]}]"
                    )
                else:
                    exclusive_claims_seen[claim_key] = f"defaults.{assignment.kind}"

    if diagnostics:
        raise TopologyError(diagnostics)

    return DesiredTopology(
        version=TOPOLOGY_VERSION,
        templates=templates,
        assignments=tuple(assignments) + tuple(derived),
        defaults=defaults_map,
    )


def topology_from_legacy_defaults(projects: Sequence[str]) -> DesiredTopology:
    """Today's hard-coded role defaults, expressed as a topology.

    Migration path: byte-for-byte the same runtime/model/role_package
    triples ``role_bindings._LEGACY_DEFAULTS`` already resolves (hermes
    orchestrator on ``gpt-5.6-sol``, claude-code implementer on ``fable``,
    codex merger on ``gpt-5.6-sol``), plus a harness lead template that
    mirrors the implementer's runtime/model/capability contract on the
    harness lane, marked optional per project.
    """

    templates = {
        "orchestrator": RoleTemplate(
            name="orchestrator",
            kind="orchestrator",
            purpose="Global portfolio orchestrator",
            runtime="hermes",
            model="gpt-5.6-sol",
            role_package="portfolio-orchestrator-v1",
            visible_panel=True,
            wake_route="orchestrator-surface",
        ),
        "implementer": RoleTemplate(
            name="implementer",
            kind="implementer",
            purpose="Project development lead/Implementer",
            runtime="claude-code",
            model="fable",
            role_package="project-implementer-v1",
            max_slices=6,
            visible_panel=True,
            wake_route="channel",
            assignment_kinds=(PRODUCT_IMPLEMENTATION,),
        ),
        "harness-lead": RoleTemplate(
            name="harness-lead",
            kind="harness",
            purpose=(
                "Harness/test lead mirroring the implementer contract on "
                "the harness lane"
            ),
            runtime="claude-code",
            model="fable",
            role_package="project-implementer-v1",
            max_slices=6,
            visible_panel=True,
            wake_route="channel",
            assignment_kinds=(HARNESS_VALIDATION,),
        ),
        "merger": RoleTemplate(
            name="merger",
            kind="merger",
            purpose="Bounded merger/reviewer",
            runtime="codex",
            model="gpt-5.6-sol",
            role_package="bounded-merger-v1",
            visible_panel=True,
            wake_route="none",
        ),
    }

    assignments: list[RoleAssignment] = [
        RoleAssignment(
            project_key=None,
            role="orchestrator",
            kind="orchestrator",
            required=True,
            lane_role="orchestrator",
        )
    ]
    for project in projects:
        assignments.append(
            RoleAssignment(
                project_key=project,
                role="implementer",
                kind="implementer",
                required=True,
                lane_role="development",
            )
        )
        assignments.append(
            RoleAssignment(
                project_key=project,
                role="harness-lead",
                kind="harness",
                required=False,
                lane_role="harness",
            )
        )
        assignments.append(
            RoleAssignment(
                project_key=project,
                role="merger",
                kind="merger",
                required=True,
                lane_role="merger",
            )
        )

    return DesiredTopology(
        version=TOPOLOGY_VERSION,
        templates=templates,
        assignments=tuple(assignments),
    )


#: The profile pool's lane names (``cells.REVIEW_LANE`` and friends) mapped
#: to the topology lane whose template governs them: the Reviewer seat
#: is the project's ``merger`` assignment.
_POOL_LANE_TO_TOPOLOGY_LANE = {
    "development": "development",
    "harness": "harness",
    "review": "merger",
}


class LaneAccountRequirements:
    """``profiles.AccountRequirementPort`` over a :class:`DesiredTopology`.

    A (project, pool lane) resolves to the template assigned to that
    project's lane (explicit assignment first, then ``defaults:``), and
    the requirement is that template's runtime's account provider. The
    template's ``profile_constraint`` is applied separately, by
    INFRA-579's ``ProfilePool.acquire(profile_constraint=...)``. A lane
    the topology does not describe, or whose runtime leases no pool
    account, gets the pre-tagging default: any Claude account.
    """

    def __init__(self, topology: DesiredTopology | None) -> None:
        self._topology = topology

    def requirement(self, project_key: str, lane_role: str) -> AccountRequirement:
        template = self._template_for(project_key, lane_role)
        if template is None:
            return AccountRequirement()
        provider = account_provider_for_runtime(template.runtime)
        if provider is None:
            return AccountRequirement()
        return AccountRequirement(provider)

    def _template_for(self, project_key: str, lane_role: str) -> RoleTemplate | None:
        topology = self._topology
        topology_lane = _POOL_LANE_TO_TOPOLOGY_LANE.get(lane_role)
        if topology is None or topology_lane is None:
            return None
        for assignment in topology.for_project(project_key):
            if assignment.lane_role == topology_lane:
                return topology.templates.get(assignment.role)
        kind = "merger" if topology_lane == "merger" else (
            "harness" if topology_lane == "harness" else "implementer"
        )
        default = topology.defaults.get(kind)
        return None if default is None else topology.templates.get(default)


def _template_to_override(template: RoleTemplate) -> RoleBindingOverride:
    # ``provider`` is a real role input (INFRA-215 gave ``RoleBinding`` and
    # ``RoleBindingOverride`` a ``provider`` field, valid on the ``hermes``
    # runtime only): it is carried straight through, so the existing
    # resolver produces a binding whose provider ``SeatPackageBinder``
    # freezes into the immutable package hash and ``hermes_pane_command``
    # emits as ``--provider``. No provider-specific branch lives here --
    # swapping a template's provider is a data change with a new hash.
    return RoleBindingOverride(
        runtime=template.runtime,
        model=template.model,
        provider=template.provider,
        role_package=template.role_package,
        max_slices=template.max_slices,
        prompt_file=template.prompt_file,
        required_skills=template.required_skills,
        optional_skills=template.optional_skills,
        goal=template.goal,
    )


def to_role_bindings(topology: DesiredTopology) -> RoleBindingsConfig:
    """Adapt a topology into the existing ``RoleBindingsConfig``.

    Only the three kinds today's resolver understands
    (``orchestrator``/``implementer``/``merger``) are carried across --
    runtime behavior keeps flowing through ``role_bindings.py`` unchanged.
    A ``harness`` assignment has no slot in that resolver yet and is
    intentionally skipped here; it exists in the topology for declaration
    and validation, not (yet) for seat provisioning.
    """

    orchestrator_override: RoleBindingOverride | None = None
    projects: dict[str, ProjectRoleBindings] = {}

    for assignment in topology.assignments:
        if assignment.kind not in ("orchestrator", "implementer", "merger"):
            continue
        template = topology.templates.get(assignment.role)
        if template is None:
            continue
        override = _template_to_override(template)

        if assignment.kind == "orchestrator":
            orchestrator_override = override
        elif assignment.project_key is not None:
            existing = projects.get(assignment.project_key, ProjectRoleBindings())
            if assignment.kind == "implementer":
                existing = existing.model_copy(update={"implementer": override})
            else:
                existing = existing.model_copy(update={"merger": override})
            projects[assignment.project_key] = existing

    return RoleBindingsConfig(orchestrator=orchestrator_override, projects=projects)


def _template_to_dict(template: RoleTemplate) -> dict[str, Any]:
    data: dict[str, Any] = {
        "kind": template.kind,
        "purpose": template.purpose,
        "runtime": template.runtime,
        "model": template.model,
        "visible_panel": template.visible_panel,
        "role_package": template.role_package,
        "wake_route": template.wake_route,
    }
    if template.provider is not None:
        data["provider"] = template.provider
    if template.model_tier is not None:
        data["model_tier"] = template.model_tier
    if template.profile_constraint is not None:
        data["profile_constraint"] = template.profile_constraint
    if template.max_children is not None:
        data["max_children"] = template.max_children
    if template.max_slices is not None:
        data["max_slices"] = template.max_slices
    if template.policy_ref is not None:
        data["policy_ref"] = template.policy_ref
    if template.prompt_file is not None:
        data["prompt_file"] = template.prompt_file
    if template.required_skills:
        data["required_skills"] = list(template.required_skills)
    if template.optional_skills:
        data["optional_skills"] = list(template.optional_skills)
    if template.goal is not None:
        data["goal"] = template.goal
    if template.claims:
        data["claims"] = list(template.claims)
    if template.assignment_kinds:
        data["assignment_kinds"] = list(template.assignment_kinds)
    if template.workspace is not None:
        data["workspace"] = {
            "name": template.workspace.name,
            "session_name": template.workspace.session_name,
            "title": template.workspace.title,
        }
    if template.unattended:
        data["unattended"] = template.unattended
    if template.profile is not None:
        data["profile"] = template.profile
    return data


def _assignment_to_dict(assignment: RoleAssignment) -> dict[str, Any]:
    data: dict[str, Any] = {
        "project": assignment.project_key,
        "role": assignment.role,
        "required": assignment.required,
        "lane_role": assignment.lane_role,
    }
    if not assignment.managed:
        data["managed"] = assignment.managed
    if assignment.session is not None:
        data["session"] = assignment.session
    return data


def render_topology_yaml(topology: DesiredTopology) -> str:
    """Deterministic YAML rendering: sorted template keys, stable shape."""

    document = topology.as_dict()
    return yaml.safe_dump(document, sort_keys=False, default_flow_style=False)

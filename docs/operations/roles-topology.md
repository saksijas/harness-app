# Role topology: desired declaration vs. observed execution

Canonical terms: this runbook's `orchestrator` kind/template is the
canonical Coordinator Role (current-code name: Orchestrator; Hermes);
`implementer` is the canonical Builder Role (Implementer; Fable project
lead; Claude lead); `merger` is the canonical Reviewer Role (Merger; Sol;
Codex Merger); `harness`/`harness-lead` is the canonical Validator Role.
Every CLI command, table name, template `kind` value, and config key below
keeps its current name verbatim -- only the Role's authority contract is
canonical. See `docs/superpowers/specs/2026-09-08-harness-canonical-contract.md`
Section 3 (Roles) and Section 14 (projection table).

INFRA-254 introduces a dedicated, versioned declarative source for the
Harness development topology -- which role templates exist, which project
each applies to, and their concurrency/visibility/wake/claim posture --
separate from the neutral runtime/model bindings that already govern how a
resolved role actually runs. This page is the map: which YAML file defines
what, which runtime records prove what actually happened, and how the two
sides relate.

## Which YAML defines what

| File | Defines | Loaded by |
|------|---------|-----------|
| `config/projects.yaml` (`projects.example.yaml`) | Registered projects: Linear team, repo path, integration branch, CI policy | `config.load_settings` -> `ProjectConfig` |
| `config/profiles.example.yaml` | Claude Max profile aliases (`max-a`..`max-d`) and their `config_dir` | operator tooling / `profiles.py` (not `Settings`) |
| `config/providers.example.yaml` | Provider routes: first-party Claude Max aliases plus the optional, explicit `bedrock` opt-in route | `provider_routes.ProviderRoutes` |
| `config/model-tiers.yaml` | Named model tiers (`haiku`, `sonnet`, `fable`) and the effort/policy each implies | tier-aware callers (not `Settings`) |
| `config/policies.yaml` (+ `policies.local.yaml`) | Global orchestration policy: mode, context thresholds, resource thresholds, `throughput` (concurrency/serialization rules), per-project `experiments` | `config.load_settings` -> `PolicyConfig` |
| `config/roles.yaml` | Either shape, discriminated by its top-level `version:` field. **Legacy (`version` absent, or any value other than `2`):** neutral role bindings for each of the three durable roles (`orchestrator`, `implementer`, `merger`) -- which runtime/model/role_package each resolves to, plus configurable prompt/skills/goal overrides (see `roles.example.yaml`). **Version 2 (INFRA-254), the file this repo ships:** the topology itself -- role *templates* (purpose, kind, provider, model tier, profile constraint, concurrency limits, visibility, package/policy references, wake route, resource claims), an optional `defaults:` mapping, and *assignments* of templates to projects (or globally, for the orchestrator), each marked required or optional (see `roles.topology.example.yaml` for an annotated reference of this shape) | `config.load_settings`: legacy -> `role_bindings.RoleBindingsConfig.model_validate`; version 2 -> `role_topology.load_topology` then `to_role_bindings` |

`config.load_settings` loads `config/roles.yaml` through
`role_topology.load_topology` whenever it declares `version: 2`, then adapts
the result into the existing `RoleBindingsConfig` via `to_role_bindings` --
runtime behavior keeps flowing through `role_bindings.py`'s resolver
unchanged; the topology only adds a place to *declare* the shape of the
deployment (which roles exist, per which project, required or optional)
rather than only its resolved runtime/model/package data. Critically
(INFRA-254 production correction below), a bad version-2 file never takes
the daemon down.

## Runtime adapters

INFRA-393 replaced the scattered `runtime == "codex"`-style literals
(`role_bindings.py`, `role_topology.py`, `launch_packages.py`,
`duo_check.py`, `codex_merger.py`, `project_teams.py`) with one typed
registry. Slice 2 keyed that registry by `(role_kind, runtime)`. The
operator's September 20 correction on this issue moved it to be keyed
by **runtime alone**: "I'd like to have an adapter for each
model/harness regardless of the role that agent is occupying." A real
adapter -- Codex, Claude Code, Hermes -- is one thing regardless of
which role currently occupies it, not a different thing per role.

`runtime_adapters.py` now owns that registry. Each entry (a
`RuntimeAdapter`) declares one runtime's capabilities, its identity
pins per role (for example the Codex adapter's fixed
`openai`/`gpt-5.6-sol` pin for the `merger` role only), which roles it
is **currently enabled for** (`roles_enabled` -- a rollout gate, not a
pairing table), which of those enabled roles can be materialized as a
launch package and how a prompt reaches it (`AGENTS.md` auto-injection
vs. an appended system-prompt file), and the name of the factory that
assembles its runtime-specific collaborators for composition, per
role.

Separately, `runtime_adapters.ROLE_REQUIREMENTS` states what ANY
runtime binding for a role must satisfy, independent of which runtime
ends up providing it: required capabilities, the role's topology lane,
and (reserved for a later slice) which packet kinds it is dispatched
through. This absorbs both `role_bindings.ROLE_REQUIRED_CAPABILITIES`
(the three roles `RoleBinding` validates) and
`role_topology.KIND_REQUIRED_CAPABILITIES` (those three plus
`harness`, which mirrors the implementer's capability contract on the
harness lane); both module-level tables are now derived aliases of
this one, unchanged in value.

Registered today, exactly matching production: `codex`
(`roles_enabled={"merger"}`, pinned to `openai`/`gpt-5.6-sol` for that
role, assembled through `build_codex_merger_stack`, not materializable
-- the Codex Merger is driven through the App-Server/desktop-owner
machinery instead), `claude-code` (`roles_enabled={"implementer"}`, no
pin, materialized through an appended system-prompt file), `hermes`
(`roles_enabled={"orchestrator"}`, no pin, materialized through
auto-injected `AGENTS.md`).

`runtime_adapters.resolve_role(role, runtime)` is the strict,
authoritative lookup: it succeeds only when `runtime` is registered
AND `role` is in that runtime's `roles_enabled` AND the role's required
capabilities are a subset of the runtime's declared capabilities.
Otherwise it raises a typed `RoleRuntimeUnsupported` naming every
runtime actually enabled for that role, so a refusal is always
actionable. `role_runtime_adapters.py` is now a thin façade over this
one registry: `resolve(role_kind, runtime)` rebuilds the exact
`(role_kind, runtime)`-shaped view every existing call site already
consumes (`duo_check.py`, `codex_merger.py`, `launch_packages.py`,
`merge_flow.py`, `project_teams.py`, `role_bindings.py`), so none of
them change shape. The looser, cross-role gate `RoleBinding`/
`load_topology` run (a runtime is valid for a role when it is known at
all AND declares that role's required capabilities -- **not** gated on
`roles_enabled`, since neither of those validators has ever asked "is
this role rolled out on this runtime", only "can this runtime do what
this role needs") is unchanged, backed by `capabilities_for_runtime`/
`known_runtimes`, both still re-exported from `role_runtime_adapters.py`.

**Enabling a role on a runtime later** is: add the role to that
runtime's `RuntimeAdapter.roles_enabled` in `runtime_adapters.py`
(plus its pin, factory, and materializability if it needs them), then
flip the topology YAML's `runtime:` field for that role and reconcile
-- a registry data change plus a topology edit, never a new call site.
Composition (`merge_flow.py`) fails closed at the point of assembly
for a runtime that is registered for validation but whose factory has
not been implemented yet -- it never silently falls back to the Codex
stack. Everything downstream of a resolved binding (settlement,
custody, CI reconciliation, activation) stays untouched by which
adapter produced it.

## Desired vs. observed

The topology YAML is **desired state**: what an operator or migration
declares should exist. It proves nothing about what is actually running.
Actual execution is proven by durable runtime records, written only as a
side effect of real provisioning/rotation/delivery:

| Runtime record | Proves |
|-----------------|--------|
| `cmux_surface_bindings` | Which cmux workspace/surface UUID a live orchestrator or lead seat actually owns, with a generation that increments on every explicit replacement. Partial unique indexes enforce at most one active Orchestrator seat and one active surface per project cell. |
| `work_claims` / `worker_bindings` | Ownership (`work_claims`: which cell is doing development/harness/review work on which issue) separated from identity (`worker_bindings`: which concrete session/profile/surface currently occupies a cell, as a monotonic per-cell generation). |
| `seat_package_bindings` / `role_package_snapshots` | Which immutable, content-hashed role-package snapshot (instructions + ordered skill manifest + goal + policy/binding data) a given seat generation is actually bound to -- an active seat never silently changes behavior because a source file changed on disk. |
| `reviewer_channels` | The live per-project reviewer channel/thread identity and delivery state (candidate SHAs delivered, heartbeat state) -- proof a merger/reviewer role is actually wired to a project's review surface. |
| `runtime_activations` | Which binary, checkout, git SHA, and schema the durable orchestrator process itself is actually running under; exactly one row is `active` at a time. |
| `profile_capacity_observations` | Append-only, per-`(profile_alias, model)` capacity evidence (`available`/`capped`) from provider-limit events or operator attestation -- the closest thing to a "provider session receipt": proof of what a profile's provider access actually looked like when observed. |

A topology assignment declaring, say, a required `merger` role for `pr2`
says nothing about whether a Codex merger seat is currently bound, healthy,
or has ever run -- only the runtime tables above can answer that. Treat the
topology as the contract a provisioning/reconciliation path is
*measured against*, never as a substitute for checking these tables.

### Orchestrator package binding

Unlike an implementer/harness cell (bound when its `worker_bindings` row is
created) or a merger channel (bound when its `reviewer_channels` row goes
`ready`), the global Orchestrator's `seat_package_bindings` row has no
seat-creation call site of its own to piggyback on -- there is exactly one
Orchestrator, and its identity is anchored entirely by the active
`cmux_surface_bindings` row (`role = 'orchestrator'`, `state = 'active'`).
`runtime.resolve_orchestrator_package` is the one place that binding is
produced, and it runs as part of normal daemon startup (`open_runtime`,
before the runtime ever reports ready) as well as the manual
`orchestrator-workspace` CLI boundary -- never lazily, and never by
inspecting a visible terminal or session to guess at an identity.

* **Startup binding.** On every daemon start (or manual `ensure`), the
  resolver reads `cmux_bindings.active_orchestrator()` for the exact active
  generation, and binds `roles.orchestrator.role_package` (from the
  version-2 `orchestrator` template, or the legacy `_LEGACY_DEFAULTS`
  orchestrator entry -- both currently resolve to `portfolio-orchestrator-v1`)
  to it. A configured `role_package` with no `prompt_file` set (the shape
  every shipped topology template uses today) still binds: it falls back to
  the role's own durable default prompt asset,
  `seat_packages._PROMPT_FILES["orchestrator"]` ->
  `prompts/hermes-orchestrator.md`, exactly the way `implementer` and
  `merger` already had defaults (`claude-lead.md`, `codex-merger.md`). Only
  a genuinely unconfigured orchestrator (`settings.roles.orchestrator is
  None` -- no override of any kind) skips binding and takes the legacy
  unmanaged `hermes chat --continue orchestrator --create-if-missing`
  command instead.
* **No-active recovery derives the ledger successor (INFRA-260
  correction 4).** No *active* `cmux_surface_bindings` row does not mean
  a genuinely first-ever boot -- a stale/retired orchestrator row can
  already exist (e.g. generation 35 replaced or lost with no successor
  ever bound). The startup resolver and
  `OrchestratorWorkspaceLifecycle._create` both derive this case's
  generation from `CmuxSurfaceBindings.next_orchestrator_generation()`
  -- the same shared, public helper `bind_orchestrator` itself uses to
  assign the next surface's generation (`MAX(generation)` across every
  historical orchestrator row, `+ 1`) -- so the package resolved/bound
  and the surface eventually committed always agree, and a stale
  generation 35 always yields 36, never a reused/duplicate 1. An empty
  ledger (genuinely first-ever boot) still yields generation 1 from
  that same helper.
* **Idempotent restarts.** Once a generation is bound, that binding is
  durable-generation-first: a repeated startup for the SAME active
  generation never re-resolves current config, never re-binds, and never
  produces a second row -- it loads and materializes the existing
  immutable snapshot every time, even if `roles.yaml`/the prompt file
  changed underneath it since.
* **Generation rollover.** A workspace rebuild (the active surface retired
  and replaced by `CmuxSurfaceBindings.replace`) produces a brand-new
  active generation; the resolver binds that new generation its own
  snapshot from current config, and the retired generation's row is never
  touched.
* **Interrupted rebuild (write-ahead successor, INFRA-260 correction 1).**
  `OrchestratorWorkspaceLifecycle._create` resolves and durably binds the
  SUCCESSOR generation's package (the explicit-`generation` seam below)
  strictly *before* `CmuxSurfaceBindings.replace`/`bind_orchestrator` ever
  commits that successor as the active surface. A crash in that window
  leaves the active surface still reporting the current generation N while
  `seat_package_bindings` durably holds a package-only row for the
  never-adopted N+1. This is expected write-ahead state, not a
  disagreement: on restart, the implicit (no-`generation`-given) resolver
  path never infers current runtime identity from
  `MAX(seat_package_bindings.generation)` -- it always resolves and reuses
  the ACTIVE surface's own generation (N) and leaves the higher, prebound
  successor row completely alone. When a later rebuild actually replaces
  the surface to that successor generation, the explicit-generation path's
  `RolePackageStore.bound()`-first check finds and reuses that exact
  immutable prebound snapshot rather than re-binding it.
* **Refusal reasons.** The resolver raises `WorkspaceRefused` (caught by
  the caller's fail-closed handling -- no orchestrator workspace is
  composed at all) with a specific `.reason` for every case that must not
  guess: `orchestrator_package_conflict` (this generation is already bound
  to a *different* snapshot), `orchestrator_package_unbound` (the binder
  could not complete -- see stderr), and the materializer's own reasons
  (`snapshot_missing`, `unsupported_runtime_adapter:<runtime>`, ...) for a
  durable-state inconsistency discovered while loading an already-bound
  generation. There is deliberately no "active surface generation
  disagrees with the ledger" refusal in the implicit path -- see
  "Interrupted rebuild" above.
* **Reading `roles status`.** Once bound, `role_reconcile._walk_orchestrator`
  finds the `seat_package_bindings` row for the active surface's generation
  and reports the orchestrator slot `adopted` (`visible_surface: true`,
  `package_id` matching the desired template's `role_package`) instead of
  `unproven` (`"no seat package binding for generation N"` -- the exact
  symptom an active surface with no bound package produces).
* **Channel health alongside the evidence chain (INFRA-278).**
  `dashboard_sources.RolesFact.channel_registration` is an additive tuple,
  the same length and order as `.roles`: entry `i` reports `roles[i]`'s
  live `channel_registrations` health as `{"active": bool, "close_reason":
  str | None, "degraded": bool, "reason": str | None, "session_id": str,
  "project_key": str | None}` (`degraded` is simply `not active`;
  `reason` is a human phrase such as `"never registered"` or
  `"closed: hub_stopped"`), or `None` when that role's observed evidence
  names no (cell/seat, session) pair to check at all -- which, by
  construction, is every role except development/harness (only
  `role_reconcile._walk_lane` ever fills in both `cell_or_seat_id` and
  `session_id`; the merger and orchestrator chains never do), so a
  role that requires no lead channel is never shown degraded for
  lacking one. A role can be `adopted` (package identity proven) and
  still `degraded` here -- the package chain and the live channel are
  independent facts, and `roles status`/the adopted counts were never a
  substitute for checking whether the seat can currently receive an
  intake offer. The Console renders this as a separate line right
  after the affected role's own row -- `channel not intake-ready:
  <reason> · reconnect: hermes-orchestrator restore-channel --project
  <p> --session <s>` (INFRA-504: `restore-channel` is now the one
  supported channel-restore command) -- leaving that role's own
  adopted/status text untouched; the line disappears the moment the
  exact reconnect in "Channel reconnect after a hub restart"
  (`channel-trust.md`) lands and the registration reports
  `active: true` again.

## Validation catalogue

`role_topology.load_topology` fails closed: it collects **every** problem
it can find in one pass and raises a single `TopologyError` carrying all of
them as `.diagnostics` (each a string starting with the offending path,
e.g. `templates.merger.runtime: ...` or `assignments[2].project: ...`) --
never one problem at a time. The checks:

* **Unknown kind** -- `templates.<name>.kind` not one of `orchestrator`,
  `implementer`, `harness`, `merger`.
* **Kind/lane_role mismatch** -- an assignment's `lane_role` does not match
  the lane its referenced template's `kind` implies (`orchestrator` ->
  `orchestrator`, `implementer` -> `development`, `harness` -> `harness`,
  `merger` -> `merger`).
* **Unknown template reference** -- `assignments[i].role` names a template
  that does not exist.
* **Duplicate ownership** -- two assignments give the same
  `(project, lane_role)` pair a template.
* **Unknown project** -- `assignments[i].project` is not in the caller's
  `known_projects`; `null` (global) is allowed only when the referenced
  template's kind is `orchestrator`.
* **Missing package/policy references** -- `templates.<name>.policy_ref` is
  not in `known_policies`; `templates.<name>.role_package` is required, and
  when the caller passes a non-`None` `known_packages`, must be a member of
  it (passing `None` skips this membership check entirely, since role
  packages have no fixed registry today).
* **Invalid provider/runtime** -- `provider` is set on a template whose
  `runtime` is not `hermes` (provider selection is only meaningful for the
  generic `hermes` runtime -- `claude-code` and `codex` already fully
  determine their own provider via the runtime name itself, mirroring
  `role_bindings.RUNTIME_ADAPTER_CAPABILITIES`'s semantics); an unknown
  `runtime` adapter; or a `runtime` that does not declare every capability
  its `kind` requires (`role_topology.KIND_REQUIRED_CAPABILITIES`, the same
  contract `role_bindings.ROLE_REQUIRED_CAPABILITIES` already enforces for
  `orchestrator`/`implementer`/`merger`, extended to `harness` mirroring
  `implementer`).
* **Invalid profile constraint** -- `profile_constraint` must match
  `^[a-z][a-z0-9-]*\*?$` (a lowercase token, optionally glob-suffixed with
  `*`, e.g. `max-*`); an *exact* (non-glob) constraint must also be a
  member of `known_profiles`.
* **Unsupported wake route** -- `wake_route` not one of `command`,
  `orchestrator-surface`, `channel`, `none`; or `orchestrator-surface` used
  on any kind other than `orchestrator`.
* **Cycles** -- a template may declare `depends_on: [<template>, ...]`;
  a dependency cycle is detected and reported (each distinct cycle once),
  and an unknown `depends_on` reference is reported separately. This is a
  YAML-level input consumed only for validation -- it does not appear as a
  field on the loaded `RoleTemplate` object.
* **Incompatible resource claims** -- two *required* assignments for the
  same project reference templates that both declare the same claim
  prefixed `exclusive:` (for example `exclusive:merge-queue`).
* **Secrets/session ids** -- any key that looks like a credential
  (`token`, `secret`, `password`, `api_key`, `credential`, `session_id`)
  anywhere in the document, or any string value shaped like a 32+
  character hex token or a UUID, is refused outright. The topology YAML
  carries selection metadata only, never a credential or a mutable session
  identity.
* **Missing required per-project kind** -- a project omitting the optional
  `harness` role is fine; a project with no `implementer` or no `merger`
  assignment at all, AND no top-level `defaults:` entry naming that kind
  (below), is a diagnostic.

## Completeness by derivation: `defaults:`

A production incident on 2026-09-07 21:20Z showed the cost of a topology
that only ever fails closed: deploying the then-current `config/roles.yaml`
into a config root whose `projects.yaml` also configured a third project
(`harness-lab`) that the topology had never heard of made `roles validate`
report it missing `implementer`/`merger` -- and made `config.load_settings`
**raise**, taking the whole daemon down until the operator removed the file.

An optional top-level `defaults:` mapping fixes the completeness half of
that problem:

```yaml
defaults:
  implementer: implementer   # template name, not a project
  merger: merger
  harness: harness-lead      # optional: also completes the harness lane
```

For every project in the caller's `known_projects` that has **no explicit
assignment at all** for a kind named in `defaults`, `load_topology` derives
one: `RoleAssignment(project_key=<project>, role=<default template>,
kind=<kind>, required=<True for implementer/merger, False for harness>,
lane_role=<the kind's lane>, derived=True)`. An explicit assignment for that
kind -- required or not -- always wins; a default is only ever a fallback
for a project the `assignments:` list never mentions for that kind. The
"missing required per-project kind" diagnostic still fires exactly when
BOTH an explicit assignment and a usable default are absent, now naming a
real gap instead of every project the topology autograph never bothered to
declare.

`RoleAssignment.derived` records which assignments came from a default
rather than an explicit YAML entry (`roles status`/tooling can display
this). `render_topology_yaml`/`DesiredTopology.as_dict` deliberately do
**not** write derived assignments back out explicitly -- only the
`defaults:` mapping plus the assignments that were actually explicit in
the source; reloading the rendered YAML against the same `known_projects`
re-derives the identical assignments, so round-tripping is exact
(`reloaded == topology`, including the `derived` flag).

`config/roles.yaml` and `config/roles.topology.example.yaml` both declare
`defaults:` for `implementer`, `merger` and `harness` (the shipped file's
merger default is the `claude-merger` Claude Code template since
INFRA-417; the example names its Claude Code merger template `merger`)
and, as belt-and-suspenders, declare `harness-lab` (the
project from the incident) explicitly too -- `defaults` exists for the
*next* project nobody remembers to add here, not as a substitute for
declaring one you already know about.

### Fail-open on a bad live topology: `Settings.topology_error`

The other half of the incident -- `load_settings` raising -- is fixed
independently of `defaults`: a version-2 `config/roles.yaml` that still
fails `load_topology` (an unknown project, a bad template, a kind with
neither an explicit assignment nor a usable default, ...) no longer raises
out of `config.load_settings`. Instead, `Settings.topology` stays `None`,
`Settings.roles` falls back to the untouched legacy `RoleBindingsConfig()`
defaults (byte-for-byte the pre-topology behavior), and every diagnostic
(joined together, never truncated) is recorded on `Settings.topology_error`.
The LEGACY (version-1) `roles.yaml` shape is unrelated and unchanged: a
malformed version-1 file still raises, exactly as before.

`hermes-orchestrator roles status` surfaces a live `topology_error` loudly:
a leading `topology invalid (legacy defaults in effect): <diagnostics>`
line on stdout, and a `topology_error` key (or `null`) in `--json` output --
so an operator watching status output sees at a glance that the file is not
doing anything, rather than silently getting quiet legacy-default behavior.

#### Durable attention receipt: `config.topology_invalid`

`roles status`/`--json` are pull-based: nothing durable recorded the fact
that a topology was invalid, so nobody watching the dashboard or Photon --
rather than manually running `roles status` -- ever saw it (Merger
correction 45eff5e6). `TopologyAttention` (`topology_attention.py`) closes
that gap by reconciling `Settings.topology_error` into a durable
`control_operations` receipt, run once at daemon startup and again on
every `OrchestratorService.tick` (a tick failure here is swallowed --
best-effort, never fatal to the tick):

- **Invalid** (`topology_error` set): exactly one `config.topology_invalid`
  row is recorded per active project cell, `state='published'`, with
  `result={"diagnostics": <topology_error>, "fallback": "legacy_defaults"}`.
  The dedup key is `config.topology_invalid:<sha256(diagnostics)[:16]>:<session_id>`,
  so an unchanged tick or a daemon restart never republishes it -- the
  existing dedup-key no-op in `ControlOperations.record` carries that
  guarantee. If the diagnostics change (a different `config/roles.yaml`
  edit, still invalid), the prior receipt for that session is superseded
  and a fresh one recorded.
- **Valid again** (`topology_error` is `None`): every still-`published`
  `config.topology_invalid` receipt is superseded (settled) --
  `ControlOperations.supersede_published` transitions it directly, the
  same way `channel_hub`/`channel_trust` resolve a daemon-owned receipt,
  rather than routing through a lead's `acknowledge`.
- **Dashboard**: `config.topology_invalid` is one of
  `dashboard_sources._CONTROL_OPERATION_ATTENTION_KINDS`, so
  `ControlAttentionProvider.latest()` surfaces it like any other
  Attention-worthy control operation, and `dashboard_render._attention_text`
  renders `roles topology invalid; legacy defaults in effect: <project>`.
- **Photon**: the `roles` status/detail topic
  (`remote/photon_status.py`) leads with `topology invalid (legacy
  defaults in effect): <diagnostics>` whenever a published receipt (or,
  failing that, `Settings.topology_error` itself) is present, ahead of
  the per-role adopted/missing/drift counts.

`roles validate` and `roles status` are unaffected by any of this --
`config.py`/`cli.py` are unchanged, `roles validate` still fails closed on
an invalid topology, and `roles status` still reads `Settings.topology_error`
directly.

`roles validate` also grew `--projects-file <path>`: it substitutes an
explicit project registry (parsed the same way `config.load_settings`
parses `config/projects.yaml`) for the live one under `--repo-root`, so a
candidate topology destined for a *different* config root -- for example
the production root from the incident -- can be checked against that root's
actual project list before it is ever deployed there. `--json` output now
also reports `diagnostics` (empty on success) and `derived_assignments`
(how many of `assignments` came from `defaults` rather than the file's own
`assignments:` list) alongside the existing `valid`/`templates`/
`assignments` counts.

## Migration from legacy defaults

`role_topology.topology_from_legacy_defaults(projects)` expresses today's
hard-coded defaults (`role_bindings._LEGACY_DEFAULTS`) as a topology,
byte-for-byte: a global `hermes`/`gpt-5.6-sol` orchestrator, a
`claude-code`/`fable` implementer per project, a `codex`/`gpt-5.6-sol`
merger per project, plus an *optional* harness-lead template per project
that mirrors the implementer's runtime/model/capability contract on the
harness lane. `to_role_bindings(topology)` adapts any topology (legacy-
derived or hand-authored) back into a `RoleBindingsConfig` -- only the
three kinds today's resolver understands
(`orchestrator`/`implementer`/`merger`) are carried across, so runtime
behavior is unaffected by adopting the topology model; a `harness`
assignment has no slot in `role_bindings.py` yet and is declared/validated
by the topology without (yet) driving seat provisioning. Round-tripping
`topology_from_legacy_defaults(...)` through `to_role_bindings(...)`
produces bindings identical to an untouched `RoleBindingsConfig()`'s
resolution for every role -- adopting the topology model changes nothing
about how an unconfigured deployment behaves today.

Provider selection (which backend a `hermes`-runtime seat talks to, e.g. an
alternate `copilot` route) is a real role input: `to_role_bindings` carries
`template.provider` into the produced `RoleBinding` (INFRA-215 added the
field, valid on the `hermes` runtime only), `SeatPackageBinder` freezes it
into the immutable package hash for the seat generation, and the composed
`hermes chat … --provider <provider>` launch consumes it. Declaring an
alternate provider is therefore a data change that yields a provider-distinct
frozen package hash -- no provider-specific runtime branch exists anywhere
on that path.

## Coordinator workspace identity

INFRA-287 ("Bind daemon and manual Coordinator lifecycle to one configured
workspace identity"). Before this, the daemon's own production composition
(`runtime.open_runtime`) constructed `OrchestratorWorkspaceLifecycle` with
no `name`/`title`/`session_name` at all, silently taking the hard-coded
legacy defaults (`name="orchestrator"`, `title="Orchestrator"`,
`session_name = session_name or name`), while the manual
`orchestrator-workspace ensure|smoke` CLI command passed its own
independently-defaulted `--name`/`--title`/`--session` flags. Nothing
forced the two launch boundaries to agree, and there was no validated,
explicitly configured Coordinator workspace identity either could bind to.

An `orchestrator`-kind template may now declare an optional `workspace:`
block naming that identity:

```yaml
templates:
  orchestrator:
    kind: orchestrator
    ...
    workspace:
      name: harness-architecture-coordinator
      session_name: harness-architecture-coordinator
      title: Harness Architecture Coordinator
```

* `workspace:` is valid ONLY on a `kind: orchestrator` template -- a
  *present* `workspace` key on any other kind is a diagnostic
  (`templates.<name>.workspace: only valid for kind 'orchestrator' ...`)
  even when its value is an explicit `null` -- key PRESENCE, not
  truthiness, is what triggers the "wrong kind" check.
* Only a genuinely OMITTED `workspace` key selects the legacy default
  (`workspace=None`, unconfigured). An explicit `workspace: null`, an
  empty `workspace: {}` block, a list, or a bare string are all rejected
  with `templates.<name>.workspace: must be a mapping with name,
  session_name and title` -- none of these silently fall back to
  "unconfigured" the way a missing key does (Reviewer correction
  2dc3c5a3: this is a fail-closed contract, not a lenient one).
* Given an actual mapping, all three keys (`name`, `session_name`,
  `title`) are required; an unknown key or a missing key is a diagnostic
  (`templates.<name>.workspace.<field>: ...`).
* `name` and `session_name` must each match the same bounded-token grammar
  every Hermes session identity rides
  (`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` -- `role_topology.
  _WORKSPACE_TOKEN_PATTERN`, `config._SESSION_NAME`,
  `orchestrator_workspace._NAME`).
* `title` must be a non-empty string of at most 80 characters, with no
  control characters or newlines and no leading/trailing whitespace.

`config.load_settings` derives `Settings.coordinator_workspace` from the
`workspace:` block of whichever template the topology's global
`orchestrator` assignment(s) name. If more than one global orchestrator
assignment names templates with *different* configured identities,
`load_settings` raises `ValueError` outright (`"conflicting configured
Coordinator workspace identities: ..."`) -- ambiguity here is never
silently resolved by picking one.

**Fail-closed, not fall back.** Every other kind of version-2 topology
mistake falls back to the legacy `RoleBindingsConfig()` defaults and
records the failure on `Settings.topology_error` (see "Completeness by
derivation" above) -- the daemon must never go down over a bad topology
deploy. A malformed `workspace:` block is the one deliberate exception:
if the raw `config/roles.yaml` document declares a `workspace:` key under
any template but the topology otherwise failed to load, `load_settings`
raises `ValueError` (carrying every diagnostic) instead of falling back.
An operator who explicitly configured a Coordinator identity must never
have it silently replaced by the legacy `orchestrator` default just
because some unrelated part of the same file was also broken.

A configured identity also cross-checks `config/hermes.yaml`: if
`hermes.wake_target.session_name` is set and disagrees with the configured
workspace's own `session_name`, `load_settings` raises -- a wake
transport that types into a different durable session than the one the
Coordinator workspace actually launched would silently miss its target.

**One resolver, two boundaries.** `coordinator_identity.
resolve_coordinator_identity(settings, *, name=None, title=None,
session_name=None)` is the ONLY place either launch boundary derives the
identity used to construct `OrchestratorWorkspaceLifecycle`:

* The daemon (`runtime.open_runtime`) calls it with no overrides --
  `resolve_coordinator_identity(settings)`.
* The manual `orchestrator-workspace ensure|smoke` CLI command calls it
  with its own `--name`/`--title`/`--session` flags (all default to
  `None`, meaning "not requested").

When `settings.coordinator_workspace` is configured, every explicit
override must be `None` or exactly equal to the configured value -- an
operator may only ever *repeat* the configured identity on the CLI, never
substitute a different one. A differing override raises
`CoordinatorIdentityConflict`, naming every differing field (configured
vs. requested); the CLI catches this before any binding/cmux/provider
effect and exits 1 with `{"error": ..., "refused":
"coordinator_identity_conflict"}`. When unconfigured, the resolver falls
back to exactly today's legacy defaults (`name="orchestrator"`,
`title="Orchestrator"`, `session_name=name`) -- an unconfigured deployment's
behavior is unchanged by this feature.

Both `orchestrator-workspace ensure`'s and `orchestrator-workspace
smoke`'s JSON output carry a `workspace_identity` object as read-back
proof of which identity actually launched. Unlike the pre-correction
shape, this is the ACTUAL resulting identity `ensure()` itself read back
from the durable binding (`session_name`) and the live/just-written
workspace (`name`/`title`, proven via a marker/title match), not simply
the pre-operation requested values -- those are reported alongside as a
separate `requested_identity` object so a caller can see whether they
ever differed (Reviewer correction 2dc3c5a3, packet 1).

**Reconciling an existing binding.** `OrchestratorWorkspaceLifecycle.
ensure()` never adopts an existing active binding as-is unless its
identity already agrees with the lifecycle's own configured
`name`/`title`/`session_name`: if the durable binding's `session_id` is
missing (`NULL`) or differs from the configured `session_name`, OR the
live workspace's ACTUAL title (read back through the port's
`workspace_title`, never a substring search) does not equal EXACTLY
the composed `f"{title} {marker}"` text, `ensure()` rebuilds through
the same `_create(replacing=...)` path any other automatic rebuild uses
(`reason="orchestrator_identity_reconciled"` on the binding
replacement) instead of a bare pane respawn -- so a changed configured
identity (a daemon restart or a manual `ensure`/`smoke` run picking up
a newly declared `workspace:` block) always leaves the workspace's
title/marker, the durable binding, the lower pane's session, and the
bound generation's package all coherent under the new identity, never a
stale title/marker or durable session surviving alongside a respawned
pane. The JSON `outcome` for this path is `identity_reconciled`;
repeating `ensure()` with the same identity afterward is idempotent
(`adopted`/`recovered`, no second rebuild, same generation).

Two identity-only cases are deliberately never trusted as an
already-matching adopt, even though a bare substring/presence check
would wrongly accept both (Reviewer correction d708e19c):

* **Title-only suffix/prefix changes.** The prior check searched the
  live title for the newly composed title text as a
  whitespace-delimited-boundary substring, so shortening a title to
  exactly its own trailing words (e.g. creating under "Harness
  Architecture Coordinator" then reconfiguring to just "Coordinator")
  read as unchanged -- "Coordinator" sits right after a space in the
  longer live title. `ensure()` instead reads the workspace's real,
  complete title and compares it for exact string equality, so any
  title-only change -- lengthening or shortening -- is caught and
  reconciled to the exact new text.
* **A missing durable session (`session_id IS NULL`, e.g. a
  bound-before-INFRA-215 legacy row).** This is not proof the
  configured session is already live -- it is unproven identity,
  exactly the gap `resolve_orchestrator_owner` itself already refuses
  to trust without a matching provider receipt. `ensure()` never fills
  the reported identity in from the request while leaving the durable
  session `NULL`; it reconciles through the same rebuild above, so the
  durable binding ends up actually carrying the configured session
  (and both wake consumers -- `OrchestratorSurfaceWakeTransport` and
  Photon's `resolve_orchestrator_owner` -- resolve it) before ever
  reporting success.

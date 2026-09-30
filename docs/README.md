# Documentation index

This is the index of current Harness documentation. Superseded delivery evidence and completed
issue history are archived, not deleted; see the last section below.

## Target architecture and implementation plan

- [Agent-centered Harness contract v2](superpowers/specs/2026-09-12-agent-centered-harness-contract.md):
  the controlling target design. A small safety core, model-led work, stable operation handles,
  linked evidence, separate session/resource lifetimes and useful cumulative learning.
- [Migration and complete Linear disposition](superpowers/plans/2026-09-12-agent-centered-harness-migration.md):
  phased vertical implementation, preserved safety/continuity requirements and the 28 Agent
  Orchestration issues open on 2026-09-12 (5 of the project's 53 open issues as of 2026-09-22).
- [Implementation refactoring audit](superpowers/plans/2026-09-12-harness-implementation-refactoring-audit.md):
  source-grounded opportunities to consolidate authority, adapters, Verdict parsing and context.
- [Publication record](superpowers/plans/2026-09-12-design-publication.md): published Linear
  documents, coverage, verification and the boundary between planning and runtime acceptance.

These documents describe planned changes, not deployed capabilities. Existing runbooks below
continue to describe supported operating boundaries. The predecessor
[v1 contract](superpowers/specs/2026-09-08-harness-canonical-contract.md) and
[role-runtime design](superpowers/specs/2026-09-06-role-runtime-experimentation-design.md)
remain historical context; their conflicting future requirements are superseded by v2. The
[original system design](archive/specs/2026-08-26-hermes-orchestration-system-design.md) is
archived (INFRA-548) for the same reason.

## Reference and lifecycle docs

- [architecture](architecture.md): components, the daemon's maintenance-tick contents, and
  which module owns which durable table.
- [work-lifecycle](work-lifecycle.md): admission through activation, with each stage's
  table/event and its refusal codes and clearing commands.
- [seat-lifecycle](seat-lifecycle.md): launch, channel, account/switching, compaction, and
  meter-exhaustion handling for a launched seat.
- [reference/cli](reference/cli.md), [reference/state](reference/state.md),
  [reference/events](reference/events.md): generated from the real CLI parser, the migrations,
  and a static source scan, respectively. Regenerate with
  `python -m hermes_orchestrator.reference_docs --write`; `--check` fails CI when stale.

## Current operator runbooks

- [administrative-wake-delivery](operations/administrative-wake-delivery.md): deliver one
  exact pending or claimed Reviewer wake administratively when the Codex delivery cannot reach
  the Reviewer seat.
- [channel-trust](operations/channel-trust.md): capture, confirm, rebind, adopt, and recover a
  `harness-control` channel-trust anchor.
- [config-adoption](operations/config-adoption.md): adopt a tracked configuration change from an
  activated runtime artifact into the live config repository, with proven rollback.
- [packet-boundaries](operations/packet-boundaries.md): the fail-closed settle/accept rule that
  keeps a subagent packet inside its declared file boundary.
- [photon](operations/photon.md): set up and use the Photon messaging command gateway, its
  closed grammar, and its trust boundary.
- [provider-caps](operations/provider-caps.md): classify, record, and recover from Claude
  subscription provider limits.
- [remote-access](operations/remote-access.md): the generated operator activation runbook for
  the launchd services and Tailscale Serve exposure.
- [restart-stalled-lead](operations/restart-stalled-lead.md): the one supported operation for
  restarting a proven-stalled classic lead. Its canonical-terms reconciliation is deferred: a
  post-INFRA-291 rebase check, to be edited only if a concrete contradiction remains after
  INFRA-291's reviewed merge (see `docs/archive/linear-hygiene-2026-09-08.md`).
- [roles-topology](operations/roles-topology.md): which configuration file defines desired role
  topology, and which durable runtime records prove what actually ran.
- [verdict-skew-recover](operations/verdict-skew-recover.md): recover a corrections-required
  verdict stranded by a legacy reviewer schema mismatch.
- [work-graph](operations/work-graph.md): the durable per-project work graph of all approved
  remaining work, beyond only admitted issues.
- [work-graph-visual](operations/work-graph-visual.md): the visual rendering adapter for the
  project work graph.

## Current roadmap

- [agent-orchestration.work-graph.json](roadmap/agent-orchestration.work-graph.json): the active
  operational roadmap. Node titles in this file are never renamed by documentation or vocabulary
  changes.
- [plans/README](superpowers/plans/README.md): the current migration entry point and historical
  foundation-phase index.
- Active plans still in progress:
  - [neutral-bindings](superpowers/plans/2026-09-06-neutral-bindings.md)
  - [pr2-controls-validation](superpowers/plans/2026-09-06-pr2-controls-validation.md), whose
    still-active Task 3 records live evidence and disposition in
    [pr2-controls-validation-evidence](superpowers/plans/2026-09-06-pr2-controls-validation-evidence.md)
    (tracked in Linear as INFRA-286 and INFRA-253), never in the archived throughput-experiments
    trial log below.
  - [role-packages](superpowers/plans/2026-09-06-role-packages.md)

## Historical delivery evidence

- [archive/README](archive/README.md): index of archived delegation plans, acceptance evidence,
  and foundation-phase delivery plans, preserved verbatim.
- `archive/issues/`: Linear issue delegation plans, acceptance criteria, and evidence from
  completed issues 178 through 245.
- `archive/plans/`: the five foundation-phase implementation plans delivered 2026-08-26, kept as
  evidence of approved authority progression, plus the two 2026-09-06 PR2 execution plans that
  carry immutable trial identifiers:
  [execution-directive](archive/plans/2026-09-06-orchestrator-execution-directive.md) and
  [pr2-throughput-experiments](archive/plans/2026-09-06-pr2-throughput-experiments.md).

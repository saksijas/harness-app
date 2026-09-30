# Role-neutral orchestration and experimentation design

> **Historical specification — target superseded 2026-09-12.** The [agent-centered Harness contract v2](2026-09-12-agent-centered-harness-contract.md) and its [migration plan](../plans/2026-09-12-agent-centered-harness-migration.md) govern future architecture and implementation where they conflict with this document. The original text below remains historical design and acceptance context, not additional v2 requirements. Existing runtime behavior, operator restrictions and immutable incident evidence are unchanged until supported migration.

Status: Proposed for operator review
Date: 2026-09-06

## Purpose

Harness is a model- and runtime-neutral coordination system. It runs one configurable Orchestrator and any number of project-scoped Implementer/Merger pairs. Hermes, Claude Code, Codex, Fable, and Sol are current deployment choices, not architectural roles or persisted workflow types.

The same abstraction also makes Harness an experimentation system. Scheduling, batching, review, validation, retry, and context policies become versioned data. Each ordinary delivery run records which policy and seat configuration produced its outcomes, allowing policies to be compared and improved without rewriting the control plane or interrupting product work.

## Design principles

1. **Roles are stable; role packages, runtimes, and models are replaceable.** The durable system knows Orchestrator, Implementer, and Merger authority contracts. A seat binds a role to a versioned instruction/skill/goal package, runtime adapter, model, capabilities, session, and project scope.
2. **The control kernel owns coordination.** Routing, lifecycle, exclusive writers, retries, capacity, and durable transitions remain deterministic. Models reason about product work through narrow role operations.
3. **Behavior is policy data.** Tunable choices are explicit, versioned, and attached to runs. Prompt prose does not secretly define scheduling behavior.
4. **Record facts, derive views.** Persist transitions, inputs, policy snapshots, decisions, and outcomes. Query cheap live facts such as process health, provider availability, Git state, and CI state directly; do not maintain stale copies as authority.
5. **Experiment on real delivery.** PR2 and other ordinary projects provide the workload. Harness does not require a parallel benchmark service or ceremonial proof run.
6. **Fail narrowly.** Recoverable failure isolates one work item and retries from current truth. Only irreversible boundaries—such as conflicting writes or merge authorization—fail closed.
7. **Human attention is a first-class result.** Product or authority decisions enter one contextual decision inbox. Routine orchestration never asks the operator to relay messages between seats.

## System model

```text
Operator
   │ decisions, priorities, visibility
   ▼
Harness control kernel
├── project/work graph and ready queue
├── role-seat registry and capability matching
├── lifecycle, leases, retries, and recovery
├── policy registry and experiment assignment
├── event journal and outcome metrics
└── adapters
    ├── runtime adapters: Hermes, Claude Code, Codex, future harnesses
    ├── model adapters: Fable, Sol, Opus, future models
    └── service adapters: Linear, GitHub, CI, cmux, Photon
         │
         ├── Orchestrator seat
         └── project cells
             ├── Implementer seat → up to N internal work slices
             └── Merger seat → bounded review, fixes, CI, and merge
```

Harness is the product and control kernel. “Hermes” is one possible runtime for the Orchestrator seat. A different harness and model can replace it without changing project, work, review, or experiment records.

## Neutral role contracts

### Orchestrator

The Orchestrator prioritizes projects, resolves ambiguous scheduling choices, summarizes system state, and escalates genuine product decisions. It operates through control-kernel commands and does not own hidden lifecycle state in chat context. Its runtime and model are independently configurable.

### Implementer

Each active project has one Implementer seat. The seat owns project understanding and manages a project-wide pool of internal work slices, up to its configured capacity. Linear issues are operator-facing outcomes or workstreams; slices are smaller execution units and need not map one-to-one to Linear.

The Implementer integrates child returns into coherent, issue-sized candidates. It refills available capacity promptly and can continue unrelated work while one candidate is under review.

### Merger

Each active project has one Merger seat. It independently reviews candidates, may make bounded plan-consistent fixes in its own leased worktree, drives CI to green, creates the sole PR, and merges. It returns one consolidated correction set when larger or judgment-bearing work is required.

The Merger records the submitted candidate SHA separately from transparent reviewer-fix commits. One project may use a different runtime or model for its Merger than another project.

## Seat configuration and capabilities

A deployment describes role bindings as data:

```yaml
orchestrator:
  runtime: hermes
  model: gpt-5.6-sol
  role_package: portfolio-orchestrator-v1

projects:
  pr2:
    implementer:
      runtime: claude-code
      model: fable
      role_package: pr2-implementer-v3
      capabilities: [subagents, structured-control]
      max_slices: 6
    merger:
      runtime: codex
      model: gpt-5.6-sol
      role_package: bounded-merger-v2
      capabilities: [structured-control, git-write, merge]
```

The persisted seat identity contains:

- project and role;
- role-package identifier and content hash;
- logical seat ID and generation;
- runtime adapter and model;
- declared and observed capabilities;
- exact session, process, and visible-surface binding;
- current lifecycle state and last durable transition.

Scheduling checks capabilities rather than runtime names. Example capabilities include structured input/output, subagents, background turns, direct Git access, bounded control connections, interactive visibility, and merge authority. Unsupported combinations are rejected at configuration or admission time, not discovered halfway through work.

## Assignable role packages

The role contract defines durable authority and required structured operations. A role package defines how a particular agent should exercise that role. Role packages are versioned data containing:

- an initial instruction or system-prompt template;
- an ordered skill manifest with required and optional skills;
- a goal template populated from project and assignment context;
- default operating policy and presentation preferences;
- required runtime/model capabilities;
- the package version and content hashes.

```yaml
role_packages:
  pr2-implementer-v3:
    role: implementer
    instructions: prompts/roles/implementer.md
    skills:
      required: [project-context, focused-verification]
      optional: [parallel-slicing]
    goal: goals/continuous-project-delivery.md
    policy: policies/pr2-throughput-v2.yaml
    requires: [subagents, structured-control]

  bounded-merger-v2:
    role: merger
    instructions: prompts/roles/merger.md
    skills:
      required: [independent-review, ci-repair]
    goal: goals/review-fix-merge.md
    policy: policies/bounded-merger-v2.yaml
    requires: [git-write, merge, structured-control]
```

Instructions, skills, and goals are independently assignable, but Harness resolves them into one immutable package snapshot when it provisions or rotates a seat. An active seat does not silently change behavior when a source file changes. Applying a new package occurs at a bounded transition, increments the seat generation, and records the old and new package hashes.

The kernel—not the prompt—enforces authority. For example, assigning a broad implementation skill to a Merger does not grant permission to mutate an Implementer worktree, and removing language from a prompt cannot bypass exclusive-writer or merge rules.

Role packages are first-class experiment variables. Harness can compare two instruction sets, skill bundles, or goal strategies while holding model, runtime, workload class, and control policy constant. This enables prompt and skill improvement without confusing it with scheduler or model performance.

## Adapter contract

Every runtime adapter exposes the smallest useful lifecycle interface:

- provision or bind a visible session;
- start or wake an exact queued turn;
- observe liveness and current activity;
- deliver a short notification envelope;
- receive direct structured role output;
- rotate with a bounded handoff;
- stop and release ownership;
- report runtime capabilities and usage.

Adapters translate native runtime mechanics into these operations. They do not define workflow meaning. Chat transcript parsing is diagnostic only; authoritative work, candidate, review, and decision results use structured control operations.

## Work model

The durable hierarchy is:

```text
Project
└── Workstream (usually a Linear issue or operator outcome)
    ├── Work slice
    ├── Work slice
    └── Candidate
        └── Review and merge attempt
```

A project cell is not created per issue. One Implementer seat may manage several admitted workstreams and up to its configured number of compatible slices across them. File overlap, dependencies, resource class, and validation exclusivity constrain which slices can run together.

Candidates are coherent review units. They need not wait for unrelated slices or contain every slice from a large workstream. A review finding may become an internal correction slice; it becomes a separate Linear issue only when independently prioritizable, operator-visible, or deferred beyond the current outcome.

## Policy as data

Operational behavior is expressed through a versioned policy document. Initial tunable fields include:

- maximum active slices per Implementer and host;
- capacity refill trigger and target latency;
- candidate batching size and maximum hold time;
- context and rotation thresholds;
- commands or resource classes that must serialize, including typechecking;
- review-fix boundary and maximum correction rounds;
- retry count, delay, and recoverable-error classification;
- readiness scoring and dependency/overlap penalties;
- notification verbosity and operator-attention threshold.

Each admitted workstream receives an immutable policy snapshot identifier. Later policy edits affect new assignments unless the Orchestrator explicitly migrates an active run. This makes behavior reproducible without freezing the runtime implementation.

Policy validation prevents impossible or unsafe settings. The kernel still enforces invariants such as one active writer per worktree, one Merger integration operation per project, bounded host resources, and explicit merge authority.

## Experiment model

An experiment compares one policy change against a baseline while ordinary delivery continues. An experiment record contains:

- experiment and variant identifiers;
- policy snapshot hash;
- role-package identifiers and hashes, including instruction, skill, and goal components;
- runtime, model, and capability bindings for every participating seat;
- project, workstream, candidate, and relevant workload features;
- start/end times and software revision;
- outcomes: candidate, corrections, PR, merge, failure, or operator decision;
- elapsed phase durations;
- model usage, shell/tool calls, resource peaks, and validation load when available;
- operator interventions, retries, rotations, and recovery events;
- guardrail violations and retained/rolled-back disposition.

The event journal remains the source for durable transitions. Experiment summaries are projections over those events plus Git/GitHub/CI truth. A small metadata table may bind events and candidates to experiment, variant, and policy IDs; Harness should not duplicate raw transcripts or build a second telemetry pipeline.

### Causal discipline

Experiments follow these rules:

1. Change one primary policy variable per trial unless testing an explicitly named policy bundle.
2. Record workload characteristics so a difficult issue is not mistaken for a poor policy.
3. Use repeated direction across several candidates rather than declaring victory from one run.
4. Retain a variant only when delivery improves and safety/quality guardrails pass.
5. Roll back configuration first. A failed experiment does not trigger a new protocol.
6. Promote a consistently successful variant to the project default, then optionally to the global default.

The initial PR2 experiments cover serial typechecking, automatic slice refill, issue-sized candidate cadence, concise one-read context, commit-ready child returns, bounded context rotation, and consolidated Merger review.

## Freshness and authority

Harness distinguishes three data classes:

| Class | Examples | Treatment |
| --- | --- | --- |
| Durable fact | assignment, candidate SHA, review verdict, lease transfer, merge | Persist once and reconcile idempotently |
| Cheap live truth | process health, provider usage, Git/PR/CI state, current resource pressure | Query on demand with freshness timestamp |
| Derived view | dashboard status, capacity, stall summary, experiment score | Recompute from durable facts plus live truth |

Cached live data may improve latency but always carries an expiry and source timestamp. It cannot block work after expiry; the operation refreshes it or proceeds under an explicit conservative fallback.

## Recovery behavior

Recovery derives the exact seat binding from project, role, seat ID, session, process generation, and worktree lease. The kernel adopts a surviving bound session after restart and replays only actionable durable work. Registration, replay, and maintenance events remain internal.

Recoverable failures do not globally block admission. Harness isolates the affected workstream, refreshes current external truth, retries the atomic operation, and keeps unrelated slices and projects moving. Operations that logically belong together—such as review settlement and lease return—are exposed as one atomic control command with idempotent recovery.

## Operator experience

The control panel presents projects and role seats rather than provider-specific sessions. Each project shows:

- Implementer and Merger runtime/model bindings;
- active workstreams and slices versus capacity;
- current candidate/review/CI state;
- live usage and resource pressure with freshness age;
- recent human-readable transitions;
- decisions requiring operator authority;
- active experiment variant and comparison result.

Routine visible messages describe outcomes: “PR2 started two implementation slices,” “Review requested for OLD-3041,” or “Merger requested three corrections.” Packet IDs, confirmations, registration chatter, and lifecycle receipts stay behind an expandable diagnostic view.

## Migration strategy

Adopt the design incrementally through a compatibility facade:

1. Introduce neutral role, role-package, runtime, model, capability, and policy objects while mapping current Hermes/Fable/Sol configuration onto them.
2. Make new scheduling and reporting code consume neutral objects. Preserve existing database columns and commands as compatibility projections during migration.
3. Move prompt-defined operational variables into validated policy data one at a time, starting with PR2 throughput controls.
4. Tag ordinary PR2 runs with policy and seat configuration metadata and derive the existing throughput scorecard.
5. Add a second configuration—such as a different Orchestrator runtime/model or project pair—to prove substitution without schema or workflow changes.
6. Remove provider-named persistence and compatibility paths only after several successful ordinary runs use the neutral interface.

This is not a rewrite. Existing working lifecycle and recovery mechanisms remain in place until their neutral replacements pass live delivery.

## Acceptance criteria

The design is operationally complete when:

1. The Orchestrator runtime and model can be changed through configuration without database migration or project workflow changes.
2. Two projects can run concurrently with different Implementer/Merger runtime-model pairs.
3. One project Implementer maintains up to six compatible internal slices without one cell per Linear issue.
4. Structured candidates, reviews, corrections, decisions, and merges flow without transcript parsing or operator message relay.
5. A restart adopts exact surviving seats and resumes actionable work without stale global blocks.
6. Every candidate can be attributed to a software revision, policy snapshot, runtime/model configuration, workload, and outcome.
7. At least two PR2 policy variants can be compared from recorded metadata, and a retained variant demonstrates improved throughput without guardrail regression.
8. Existing Hermes + Fable + Sol deployments continue to work through the compatibility facade throughout migration.
9. Any role's instruction/skill/goal package can be changed at a bounded seat transition, with the exact package snapshot attributable in later outcome analysis.

## Non-goals

- Building a general distributed workflow engine.
- Inventing a universal agent-to-agent language beyond the required structured operations.
- Persisting model chain-of-thought or relying on chat prose as workflow authority.
- Replacing Linear, Git, GitHub, or CI as the source of their native facts.
- Automatically changing production policy from one experiment result without review.
- Pausing PR2 delivery to complete the architectural migration.

# Harness canonical contract

> **Historical specification — target superseded 2026-09-12.** The [agent-centered Harness contract v2](2026-09-12-agent-centered-harness-contract.md) and its [migration plan](../plans/2026-09-12-agent-centered-harness-migration.md) govern future architecture and implementation where they conflict with this document. The original text below remains historical design and acceptance context, not additional v2 requirements. Existing runtime behavior, operator restrictions and immutable incident evidence are unchanged until supported migration.

Status: Reviewed and merged via PR #211 (2026-09-08); fresh architecture audit outstanding (INFRA-290)
Version: 1.0.1
Date: 2026-09-08
Supersedes: none (extends the two prior specs)

Prior specs extended by this document:

- `docs/archive/specs/2026-08-26-hermes-orchestration-system-design.md`
  (the approved Hermes orchestration system design; archived, INFRA-548)
- `docs/superpowers/specs/2026-09-06-role-runtime-experimentation-design.md`
  (the role-neutral orchestration and experimentation design)

## Purpose and scope

This document is documentation only. It changes no product behavior, no schema, no
CLI surface, and no running process. It defines the canonical Harness vocabulary
and contract: the fixed set of terms, roles, lifecycle stages, typed outcomes, and
invariants that every future implementation slice MUST conform to, regardless of
which concrete runtime, model, or vendor performs the work.

Harness is a model- and runtime-neutral coordination system. The 2026-09-06 design
already established that Hermes, Claude Code, Codex, Fable, and Sol are current
deployment choices, not architectural roles or persisted workflow types. This
document extends that principle to the whole system: every current runtime name in
this codebase and its operator-facing surfaces is a deployment choice PROJECTED
onto the canonical contract defined here. That includes, without limitation:

| Current name | Canonical projection |
|---|---|
| Hermes | one Coordinator runtime binding |
| Claude Code | one Builder runtime adapter |
| Codex | one Reviewer runtime adapter |
| Fable | one model binding for a Builder seat |
| Sol | one model binding for a Reviewer seat |
| cmux | one Environment surface adapter (visible terminal panes) |
| Linear | one Connector for Work Item projection |
| GitHub | one Connector for Checkout, Commit, and pull-request truth |
| Photon | one restricted Connector for operator notification and command intake |

### Hard rule: existing names are never renamed

This is documentation-only and introduces no renaming obligation anywhere in the
running system or its history. The following MUST keep their existing names
unchanged, verbatim, forever, regardless of how far canonical-contract adoption
proceeds:

1. The active operational roadmap (`docs/roadmap/agent-orchestration.work-graph.json`
   and any successor roadmap document) MUST keep every node's `title` field exactly
   as written. A canonical rewrite of this spec MUST NOT trigger a roadmap title
   edit.
2. Every completed historical Linear issue title (for example, every `INFRA-*`
   issue already merged and closed) MUST keep its exact original title forever.
   Historical titles are a durable record of what was actually decided and shipped;
   they are never retroactively renamed to match new vocabulary.
3. Existing CLI subcommands, durable table names, event types, and configuration
   keys MUST NOT be renamed as a side effect of adopting this contract. Section 13
   (Sequencing rule) and Section 14 (Lossless compatibility projection) define how
   canonical vocabulary is introduced alongside these names, never in place of them,
   until a legacy path is proven obsolete and explicitly deleted.

A future implementation slice that touches vocabulary MUST cite this section before
renaming anything that already exists in code, configuration, or Linear.

### What this document is not

This document does not authorize any renaming, migration, or code change on its
own. It does not replace `docs/operations/*.md`, which remain the operational
runbooks for today's concrete mechanisms. It does not replace the two prior specs;
it gives their shared vocabulary one canonical name each, and adds the lifecycle,
typed-outcome, and read-model contract that the 2026-09-06 design assumed but did
not fully specify.

## Harness decomposition

Harness decomposes into exactly five components. Every future capability MUST be
assignable to exactly one of these five; a capability that cannot be assigned to
one is a sign the decomposition is being violated, not that a sixth component is
needed.

| Component | Authority | MUST NOT | Current-code projection |
|---|---|---|---|
| Core | Owns all durable lifecycle State, the event journal, leases, queue ordering, and activation. The only component that may perform a durable write that changes lifecycle State. | Reason about product content, render UI, or hold a provider credential. | The control kernel: the SQLite journal (`state.db`), the private queue (`admitted_issues`), `cells.py` (`ProjectCellService`), worktree and restart leases (`worktrees.py`, `lead_restart_claims`), and `activation.py` (`runtime_activations`). |
| Agents | Hold Seats and perform product or validation work inside a Role's authority contract (Section 3). | Grant themselves authority Core has not durably recorded, or mutate another Agent's Environment. | Role holders: the Coordinator (Hermes), Builder (Fable-backed Claude Code lead), Reviewer (Sol-backed Codex merger), Validator (harness-lane lead). |
| Environments | Provide one leased, isolated place for one Agent to do work: a Checkout plus a supervised runtime process tree. | Outlive their Lease, or be shared by two Agents at once. | Leased git worktrees plus their managed process groups; cmux surfaces/panes; the resource governor's admission classes. |
| Connectors | Translate Core's typed commands into calls against one external system, and translate that system's state back into Core's typed vocabulary (Section 11). | Define workflow meaning, retain private authoritative state Core cannot see, or accept a command whose evidence Core did not supply. | The Linear, GitHub, CircleCI, cmux, Codex App Server, and Photon adapters (`linear.py`, `circleci.py`, `cmux.py`, `codex_rpc.py`, `remote/photon_sidecar.py`). |
| Console | Presents the one read model (Section 12) to a human and carries an operator Decision (Section 6) back into Core. | Maintain a private copy of lifecycle State, or execute a mutation that bypasses Core's typed Control API (Section 9). | The local dashboard, the restricted operations console (`serve-console`), and the operator decision inbox rendered from `control_operations`/Attention sources. |

Each component's authority is exclusive: Environments MUST NOT decide lifecycle
State, Connectors MUST NOT decide lifecycle State, and Console MUST NOT decide
lifecycle State. Only Core decides lifecycle State, always through a durable
transaction (Section 8).

## Roles

Harness recognizes exactly four durable Roles. A Role is a fixed authority
contract; it is independent of runtime, model, or vendor. Section 4 defines how a
Role is bound to a concrete Agent (a Seat); this section defines only the
contract itself.

| Role | Authority contract | MUST write | MUST NOT |
|---|---|---|---|
| Coordinator | Prioritizes Work Items, admits explicitly supplied work, resolves ambiguous scheduling choices, assigns capacity, and escalates a genuine product or authority Decision to Console. | Queue priority, admission, assignment intent, and escalation records, all through Core's typed commands. | Hold hidden lifecycle State in chat context or session memory. Every fact the Coordinator needs to act again MUST already be durable in Core before the Coordinator's turn ends. |
| Builder | Owns project and Work Item understanding, decomposes a Work Item into Slices, runs and integrates Slices into a Candidate. | Slice claims, Slice results, and Candidate content, inside its own leased Environment only. | Create a pull request. Merge. Touch a Reviewer's or Validator's leased Environment. A Builder that reaches a review boundary emits a Candidate and stops; it never becomes its own Reviewer. |
| Reviewer | Independently reviews a submitted Candidate, may make bounded plan-consistent fixes in its own leased Environment, drives CI to green, creates the sole pull request, and merges. | The Verdict, any reviewer-fix commits (recorded separately from the submitted Candidate SHA), the pull request, and the Delivery record. | Implement a correction beyond a bounded mechanical fix. Amend a Builder-authored commit's authorship. Resolve a real code conflict by guessing intent. Route a defect to a Slice directly, bypassing the Builder. |
| Validator | Runs harness-lane validation: maintains and extends the project's own test/verification surface, independent of product delivery. | Harness-lane Slices, harness-lane Candidates, and validation Results, inside its own leased Environment. | Publish a product Candidate. Create a pull request against the product delivery path. Perform product implementation work outside its authorized assignment kind (see `assignment_kinds.HARNESS_VALIDATION`). |

### Role projection table

| Canonical Role | Current-code / operator term |
|---|---|
| Coordinator | Orchestrator; Hermes |
| Builder | Implementer; Fable project lead; Claude lead |
| Reviewer | Merger; Sol; Codex Merger |
| Validator | harness-lane lead; `harness-lead` role template |

The projection is total and lossless in both directions: every Coordinator fact in
this document maps to exactly one current Orchestrator/Hermes fact, and vice
versa, with no residue. The same holds for Builder/Implementer, Reviewer/Merger,
and Validator/harness-lead. Section 14 gives the consolidated table.

## Seat and Run

### Seat

A Seat is the durable binding of one Role to one project plus one immutable Role
Spec. Formally:

```
Seat = (Role, Project, Role Spec)
```

- A Seat's Role Spec MUST be immutable once bound: it is a content-hashed snapshot
  of instructions, an ordered skill manifest, a goal template, and policy/binding
  data, exactly as `role_packages.RolePackageSnapshot` already defines (canonical
  projection: `role_packages.py`'s immutable snapshot, bound per `(seat_id,
  generation)` in `seat_package_bindings`).
- A Seat MUST NOT rebind its Role Spec in place. Applying a new Role Spec MUST
  occur at a bounded transition that increments the Seat's Epoch (Section 7) and
  records both the old and new Role Spec hashes. `role_packages.RolePackageConflict`
  already enforces the non-rebind half of this rule; canonical adoption MUST NOT
  weaken it.
- A Seat's identity (project, Role, logical seat id, Epoch) is stable even when its
  runtime adapter, model, and visible surface binding change underneath it across
  an Epoch transition.

### Run

A Run is the execution of one Seat against one Environment for one Brief:

```
Run = (Seat, Environment, Brief)
```

A Run is the unit that actually does work. Many Runs may occur across a Seat's
lifetime (each rotation, each wake, and each resumed turn of an eligible live
task is a new or continued Run; an archived task is never resumed, see the rule
below), but a Seat's authority contract and Role Spec do not change merely
because a new Run starts.

### Rule: archived tasks are permanently ineligible

A chat or task that has been archived (a Codex task, a Hermes chat session, a
Claude session, or any other runtime-side conversation identity a Seat was
bound to) is terminal. Ordinary continuation and replacement are two different
things, and this contract keeps them apart:

- Ordinary continuation applies only to an eligible LIVE task: the same bound
  identity resumes from a fetched durable Brief (the rule below), within the
  same Seat Epoch.
- Replacement applies whenever durable state points at an archived identity.
  Core MUST fail closed. It MUST NOT unarchive, resume, reactivate, or rebind
  the archived chat or task for any Role or any continuation, and it MUST NOT
  deliver a Wake or a Brief to it. Core MUST preserve the archived chat exactly
  as it is (it is evidence), create a fresh task, increment the Seat's Epoch
  (generation), record the replacement durably (old identity, new identity,
  new Epoch, reason), and start the replacement Run only from the exact
  durable Brief. The archived identity never receives a wake or a continuation
  again.
- An archived identity is a proven terminal fact, never an `ambiguous` one, so
  the replacement procedure above is the only legal transition from it.

No procedure elsewhere in this document (Environment `start` or `receive`,
`restart-stalled-lead`, lead rotation, handoff resume, wake redelivery) may be
read as permission to resume an archived task. Wherever such a procedure meets
an archived binding it MUST take the replacement path above.

### Brief

A Brief is the ONLY continuation input for a Run. A Brief is an exact, durable
instruction body: a specific record Core can fetch byte-for-byte, never a
summary, never terminal text a human or model happened to type into a pane.

- A Brief MUST be a durable row a Run fetches through Core's typed read path, not
  a value inferred from what is currently visible on a screen or in a transcript.
  Current-code projections of a Brief include `lead_assignments.instruction_body`,
  a `HandoffDocument` (`handoffs.py`), and a `control_operations` packet payload.
- A Run MUST NOT treat display truncation, a compacted context window, or a
  partially scrolled pane as authoritative. If what is on screen and what Core
  holds durably disagree, Core's durable record wins, always.

### Rule: Brief-only continuation

A Run resumes only from a fetched durable Brief. This is not a convention; it is
already how the concrete system works, and canonical adoption MUST preserve it
exactly:

```
hermes-orchestrator intake-poll --session <session-id>
   -> returns exactly one schema-validated envelope
      (HERMES_WORK_READY <id> | HERMES_CORRECTION_READY <id>)
hermes-orchestrator intake-ack --session <session-id> --packet <id> --offer <token>
   -> records delivery; only this exact call removes the offer
```

The poll (`intake-poll`) returns an opaque pointer, never the Brief's content
inline; the Run then reads the actual Brief from durable state by that id. The
acknowledgement (`intake-ack`) is bound to the exact session, packet, and offer
token, and is the only event that marks a Brief delivered. A Run that resumes
without going through this fetch-then-acknowledge shape (for example, by
re-deriving its next action from chat history alone) violates the canonical
contract even if it happens to produce a correct outcome, because the outcome is
then unprovable after the fact.

Brief-only continuation is a rule about WHAT a Run may resume from, never about
WHICH identity may resume. It grants no permission to unarchive or resume an
archived chat or task (Section 4, archived tasks are permanently ineligible). A
Brief whose durable addressee turns out to be an archived identity MUST be
re-addressed to the replacement Run under the new Epoch and MUST NEVER be
delivered to the archive.

## Lifecycle

Every unit of work moves through seven durable stages, with one terminal
disposition:

```
Work Item -> Attempt -> Slice -> Candidate -> Verdict -> Delivery -> Completion Check
                                                                            |
                                                                       Remainder
                                                            (continue | follow_up | dismiss)
```

### Stage definitions

| Stage | Definition | Stable identity | Owner Role | Durable record |
|---|---|---|---|---|
| Work Item | One operator-admitted unit of outcome-scoped work. | Work Item id (a Linear issue id). | Coordinator (admits); Builder (executes). | `admitted_issues` row. |
| Attempt | One occupancy of a Work Item by one Seat generation. | `(work_item_id, seat_id, generation)`. | Coordinator (assigns); Builder or Validator (occupies). | `lead_assignments` packet; `work_claims`/`worker_bindings` occupancy. |
| Slice | One bounded internal execution unit inside an Attempt. | Slice/packet id (a subagent packet id). | Builder or Validator. | `subagent_packets` row, with its `allowed_files_json` claim. |
| Candidate | One coherent, reviewable unit of committed change at an exact frozen Commit. | Candidate SHA plus manifest digest. | Builder (emits) or Validator (emits, harness lane only). | An immutable `CandidateManifest` (`manifests.py`, `emission.py`). |
| Verdict | One Reviewer's structured judgment on exactly one Candidate SHA. | `(project, issue, reviewed_sha)`. | Reviewer. | `submitted_verdicts` row; `lead_corrections` on a rework Verdict. |
| Delivery | The durable act of making an approved Candidate part of the project's integration history, plus any consequent runtime activation. | Merge commit SHA; `activate:<merge_sha>` intent id. | Reviewer (merges); Core (activates, if self-host). | Merge record; `activation_applies` row. |
| Completion Check | The reconciliation that confirms a Work Item's queue and external projection now agree with Delivery. | `(work_item_id, delivery_id)`. | Core. | Queue-complete transition; Linear projection reconcile. |

### Entry and exit conditions

- A Work Item MUST NOT enter Attempt until the Coordinator has explicitly admitted
  it (Section 1's non-goal of scanning or discovering work is unchanged by this
  contract).
- An Attempt MUST NOT enter Slice until a Seat holds a live occupancy claim for
  that Work Item.
- A Slice MUST NOT enter Candidate until it has `settle`d inside its declared
  `allowed_files` boundary (`packet-boundaries.md`'s fail-closed settle/accept
  rule is the canonical enforcement mechanism and MUST NOT be weakened by
  canonical adoption).
- A Candidate MUST NOT enter Verdict until it is frozen: a clean tree, a pushed
  branch head, and a base on the integration branch, exactly as
  `emission.CandidateEmitter` already requires.
- A Verdict of `corrections_required` MUST re-enter Attempt (a new Slice or a
  continued Attempt), never Delivery.
- A Verdict of `approved` MUST enter Delivery only through the Reviewer's own
  merge action; Core MUST NOT merge on the Reviewer's behalf.
- A Completion Check MUST NOT report done until Delivery is durably present and
  the external projection (Linear) has been read and idempotently updated.
- Completion Check MUST always produce a Remainder: `continue` (more Work Item
  content remains, re-enter Attempt), `follow_up` (new Work Item admitted from
  the Delivery's discoveries), or `dismiss` (no further action; the Work Item is
  closed with nothing carried forward).

### State diagram

```mermaid
stateDiagram-v2
    [*] --> WorkItem
    WorkItem --> Attempt: admit + assign
    Attempt --> Slice: decompose
    Slice --> Slice: settle + refill capacity
    Slice --> Candidate: integrate
    Candidate --> Verdict: submit for review
    Verdict --> Attempt: corrections_required
    Verdict --> Delivery: approved
    Delivery --> CompletionCheck: merge + activation
    CompletionCheck --> Attempt: Remainder = continue
    CompletionCheck --> WorkItem: Remainder = follow_up
    CompletionCheck --> [*]: Remainder = dismiss
```

### Lifecycle projection table

| Canonical stage | Current-code / operator projection |
|---|---|
| Work Item | Linear issue; `admitted_issues` row |
| Attempt | Lead assignment; lane occupancy (`lead_assignments`, `work_claims`) |
| Slice | Subagent packet; internal work slice (`subagent_packets`) |
| Candidate | Candidate manifest at an exact frozen HEAD (`CandidateManifest`) |
| Verdict | Review verdict; corrections (`submitted_verdicts`, `lead_corrections`) |
| Delivery | Merge plus post-merge activation (`merge_flow.py`, `post_merge.py`) |
| Completion Check | Queue-complete; Linear reconcile |
| Remainder | Handoff, follow-up admission, or dismissal (`handoffs.py`; a new roadmap/Work Item node; a closed issue with no follow-up) |

## Typed outcomes

Harness recognizes exactly three typed outcome records. Terminal text (anything a
model or human typed into a pane or chat transcript) is NEVER a Result, a Receipt,
or a Decision. Only a durable, schema-validated record of one of these three
shapes counts.

### Result

The typed outcome of one operation.

| Field | Requirement |
|---|---|
| `disposition` | Exactly one of `achieved`, `refused`, `failed`, `ambiguous`. |
| `reason` | A closed, enumerable code, never free text alone. |
| `evidence_refs` | Zero or more durable references (event ids, SHAs, row ids) proving the disposition. |

- Emitted by: the component that performed the operation (Core for a durable
  transition, a Connector for an external effect, an Environment probe for a
  health check).
- Consumed by: the caller that requested the operation, and Core's journal.
- Idempotency key: the operation's own idempotency key (Section 8); replaying the
  same key MUST return the same stored Result, never re-execute the operation.
- Current-code examples: `RestartReport` (`verified`/`unverified` from
  `restart-stalled-lead`), `PacketRefused` (`packet-boundaries.md`), `TrustRefused`
  (`channel-trust.md`), `WorkspaceRefused` (`roles-topology.md`).

### Receipt

The durable acknowledgement that an exact packet was received.

| Field | Requirement |
|---|---|
| `kind` | A closed vocabulary member (Core MUST refuse a free-text kind; see `control_operations.CONTROL_KINDS`). |
| `dedup_key` | Guarantees at most one live Receipt per key. |
| `declared_count` / payload hash | The exact content the sender declared, so a receiver can prove it received THAT content and not a different one. |
| `state` | `published` -> `acknowledged` (or superseded). |

- Emitted by: Core, on behalf of the sender, at the moment a packet is durably
  recorded and delivered.
- Consumed by: the receiving Seat's Run, which MUST `intake-ack` (or the
  equivalent typed acknowledgement call) to settle it.
- Idempotency key: `dedup_key`; a re-send with the same key MUST NOT create a
  second live Receipt.
- Current-code projection: `control_operations` rows; `lead_assignments` packets;
  `channel_trust_anchor.captured`/`retired` events carry the same shape.

### Decision

An operator or authority Decision with a stable id, its options, the chosen
option, and provenance.

| Field | Requirement |
|---|---|
| `decision_id` | Stable, durable, never reused. |
| `options` | The enumerated choices actually offered. |
| `chosen` | Exactly one of `options`, or an explicit `none` if the Decision expired unresolved. |
| `provenance` | Who or what proposed it, and who or what confirmed it (an operator confirmation phrase, a Console mutation, a Photon confirmed command). |

- Emitted by: Console, on behalf of Core, whenever a genuine product or authority
  choice is escalated (a stall consultation, an ambiguous scheduling choice, a
  destructive-exception request).
- Consumed by: Core, which applies the chosen option through the typed Control
  API (Section 9), never by re-parsing a chat reply.
- Idempotency key: `decision_id` plus a request-scoped idempotency key on the
  confirming call, mirroring the console's existing short-lived confirmation
  token plus audit event, and Photon's confirmation-phrase plus message-id replay
  guard.

### The terminal-text rule

Terminal text is diagnostic only. A Run's chat output, a pane's visible content,
and a transcript summary MUST NEVER be treated as a Result, a Receipt, or a
Decision. This restates, as a hard reserved-vocabulary rule, what
`docs/superpowers/specs/2026-09-06-role-runtime-experimentation-design.md`
already establishes: "Chat transcript parsing is diagnostic only; authoritative
work, candidate, review, and decision results use structured control operations."

## Reserved terms

Each term below is reserved for exactly one canonical meaning. A future
implementation slice MUST NOT use the term for its anti-meaning, even informally
in code comments or Linear issue text, once this contract is adopted for new
work.

| Term | Canonical meaning | Anti-meaning (never use it for) | Current-code projection |
|---|---|---|---|
| State | A durable lifecycle position of a Work Item, Attempt, Slice, Candidate, Verdict, or Delivery. | An observed liveness verdict (that is Health). A UI toggle. | `IssueState`; `reviews.state`; `project_cells` lifecycle states. |
| Health | An observed liveness/readiness verdict about a live process, connection, or provider. | A durable lifecycle State. Health is always re-derived live; it is never itself stored as authority. | `StallDetector.evaluate`; `process_identity.live_claude_root`; `/healthz` probes. |
| Version | An immutable content-addressed revision of a Spec or configuration document. | A git Commit. A running process's uptime. | Role package snapshot content hash (`role_packages.resolve_snapshot`). |
| Commit | A git commit identity: one SHA in one repository. | "Committing" to a plan, a decision, or a course of action; use `Decision` or `approved` for that. | A 40-character git SHA, as already validated by `activation._SHA_PATTERN`. |
| Epoch | A monotonic generation boundary, such as a runtime activation generation or a Seat generation. | A wall-clock time period. A calendar release cycle. | `generation` columns on `cmux_surface_bindings`, `worker_bindings`, `seat_package_bindings`. |
| Lease | Exclusive, time-bounded write authority over one Checkout. | A read-only reservation. A queue position. | Worktree leases (`worktrees.py`); `lead_restart_claims`; profile leases. |
| Wake | A signal-only notification that carries no payload. | A message that itself carries the Brief's content; a Wake only ever points at a durable Brief to fetch. | `wake_deliveries`; the dedicated `hermes-control` channel wake. |
| Checkout | One concrete filesystem tree at an exact Commit. | An abstract "the repository" with no pinned Commit. | A leased git worktree. |
| Panel | One user-visible surface bound to a Role holder. | A durable authority boundary; visibility is not authority. | `visible_panel` on a role template; a cmux pane; a Codex task view. |

Two related terms used throughout this document but not independently reserved
above (because they compose the reserved terms rather than adding new meaning):

- **Environment** (Section 2) is one Checkout plus one supervised runtime; it is
  never itself a Lease, though holding one requires holding a Lease over its
  Checkout.
- **Seat** and **Run** (Section 4) are defined in full there; they are not
  redefined here.

## Identities, concurrency, idempotency, uncertainty

### Stable identity

- Every durable object in Harness MUST have a stable id assigned at creation and
  never reassigned. Work Item, Attempt, Slice, Candidate, Verdict, Delivery,
  Result, Receipt, Decision, Seat, and Run each have their own id shape (Section
  5 and Section 6 give the concrete field per record).
- A derived path (a worktree directory, a rendered config file, a computed
  Mermaid node id) MUST be computed from a stable id, never discovered by
  scanning the filesystem or a live surface and inferring identity from what is
  found there. `work_graph_render.emit_mermaid`'s deterministic id map is the
  canonical example: the same durable rows always produce the same derived ids.
- An archived chat or task identity is terminal and never reusable. Durable
  state that still names it is stale for continuation, not authoritative: Core
  MUST fail closed and run the replacement procedure (fresh task, new Epoch,
  exact durable Brief; Section 4) rather than rebinding, unarchiving, or
  resuming it.

### Optimistic concurrency

- Every durable mutation to a shared record MUST use compare-and-set on a
  version or Epoch field, never a blind overwrite. `RolePackageStore`'s
  write-once-by-hash binding, `renew_restart_claim`'s CAS on `(session_id,
  claim_token, state='held')`, and `CmuxSurfaceBindings.replace`'s
  generation-scoped replace are the canonical patterns.
- A CAS miss MUST be treated as a durable, expected outcome (a `Result` of
  `refused`, reason `stale` or equivalent), never retried blindly without
  re-reading current truth first.

### Idempotency

- Every externally visible command MUST carry an idempotency key. A repeated
  call with the same key MUST return the previously stored `Result` rather than
  re-executing the effect. This is already the pattern for Linear projection
  ("All external transitions are idempotent... A retry must not duplicate or
  reverse a newer human action"), for `control_operations` dedup keys, and for
  Photon's message-id replay guard (`confirmation_replayed` vs. an identical
  redelivered message id returning the stored result).

### Uncertainty: the ambiguous rule

Any outcome that cannot be proven MUST be reported `ambiguous` and MUST fail
closed. `ambiguous` is never silently treated as success, and it is never
silently treated as failure either; it MUST surface for corroboration before
the affected Work Item, Attempt, or Delivery proceeds.

The canonical example is the activation apply protocol (`activation.py`,
`post_merge.py`): an applied activation moves through `activated -> restarted ->
verified | rolled_back | ambiguous | refused`. `verified` requires a positive,
reproducible proof (the checkout's exact SHA, a clean implementation tree, and a
schema-migration maximum matching the live database); anything short of that
proof is `ambiguous` or `refused`, never `verified` by default. A failed or
ambiguous activation attempt is recorded durably as `failed` while the PRIOR
activation stays active; this is the rollback-with-proof pattern: rollback is
never a guess about what was safe before, it is a return to the last row that
itself already carried a positive verification proof.

This same pattern generalizes: a `restart-stalled-lead` reconnect proof that
cannot positively correlate the replacement process to the respawned surface
reports `unverified` (Harness's Result disposition `ambiguous` in this
document's vocabulary) and takes NO further destructive action; the surface is
left exactly as respawned for an operator to inspect. Canonical adoption MUST
preserve this fail-closed posture; it MUST NOT introduce a "probably fine, mark
it done" fallback anywhere in the lifecycle.

## Typed Control API

Every command that changes durable State MUST have this shape:

| Element | Requirement |
|---|---|
| Typed request | A closed, schema-validated input shape; no free-text intent parsing. |
| Typed `Result` | Exactly the shape in Section 6; never bare success/failure text. |
| CAS precondition | The command names the version/Epoch it expects to act against (Section 8). |
| Idempotency key | Present on every externally visible command (Section 8). |
| Actor/Role authority check | Performed BEFORE any durable write, never after. |

Example of the existing shape this contract canonizes (the daemon's
code-owned seat-capacity observation, `ProjectCellService.report_provider_limit`):
the input is a frozen `SeatCapacityObservation` built from managed runtime
state and the seat's own surface, never caller text. The transition fails
closed on an unknown cell, a foreign session or process, a changed binding
generation, a non-live cell, or ambiguous terminal evidence, and only then
records a fact; it never records a partial or best-guess fact.

### Reads

Every read of lifecycle State MUST go through the one read model defined in
Section 12. There is no second, component-private read path for lifecycle
State. A live fact (process Health, Git state, CI state) MAY be queried directly
by whichever component needs it, but MUST NOT be cached as if it were durable
lifecycle State (Section 12 makes this precise).

### No caller-supplied derivable evidence

A command MUST NOT accept caller-supplied evidence or identity that Core can
derive itself. If Core can compute the changed-path set for a worktree, the
caller MUST NOT be allowed to instead assert "these are the only changed
files" and have that assertion trusted; `packet-boundaries.md`'s incident (a
narrowed `allowed_files` scan let an out-of-claim file hide) is the canonical
cautionary example, and its fix -- always re-derive the complete changed-path
set from the worktree itself, never from what the caller claims -- is the
canonical enforcement of this rule.

## Environment operations

Every Environment exposes exactly six operations. A new Environment adapter
(a new Connector, a new runtime) MUST implement all six before it may hold a
Lease.

| Operation | Definition | Preconditions | `Result` on success | Current-code projection |
|---|---|---|---|---|
| `start` | Provision or bind a leased Checkout and a supervised runtime for one Seat. | The Seat holds no other live Environment for this project; capacity is available; the Seat's bound chat or task is live and not archived (an archived binding takes the replacement path of Section 4: fresh task, new Epoch, exact durable Brief; never unarchive or resume). | `achieved`, Lease id, Checkout Commit. | Lane/cell start plus activation confirm (`ProjectCellService`, `start-lane`). |
| `deliver` | Emit a Candidate (or a Handoff) from this Environment for downstream consumption. | The Environment's tree is clean and pushed; the Candidate is frozen (Section 5). | `achieved`, Candidate SHA and manifest digest. | Candidate submit (`emission.CandidateEmitter`); handoff submit (`submit-handoff`). |
| `receive` | Fetch the next Brief for this Environment's Run, then acknowledge it. | A live Receipt is `published` and addressed to this Seat's session, and that session's chat or task is live and not archived; a Brief or Wake MUST NEVER be delivered to an archived identity. | `achieved`, Brief id. | Intake fetch plus ack (`intake-poll`, `intake-ack`). |
| `inspect_health` | Report this Environment's current liveness and activity, live, uncached beyond a stated freshness bound. | None; MAY be called at any time. | `achieved` with a Health verdict (never a State). | `StallDetector.evaluate`; `provider-probe`; `/healthz`. |
| `checkpoint` | Durably commit and push current work so it survives Environment loss. | The Environment holds a live Lease. | `achieved`, checkpoint Commit SHA, remote-reachability proof. | WIP checkpoint plus durable git checkpoint (`worktrees.py`). |
| `retire` | Release the Lease and reclaim the Checkout. | Every required commit is pushed and remote-reachable; no managed process still depends on the Checkout. | `achieved`, Lease released. | Lease release plus worktree cleanup (`git worktree remove`, `worktrees.reclaim_completed`). |

`retire` MUST NEVER use raw recursive deletion as its normal mechanism, and MUST
NEVER remove a Checkout while dirty, untracked, uncommitted, or unpushed state
remains, unless that state has first been resolved through `checkpoint` or an
explicit operator override recorded as a Decision.

## Common external-effect states

Every Connector MUST report an external effect using exactly this small state
vocabulary, and no other:

```
intended -> attempted -> confirmed | refused | failed | ambiguous
                              |
                        (compensation, if reachable)
```

| State | Meaning |
|---|---|
| `intended` | Core has decided the effect should happen but has not yet called the Connector. |
| `attempted` | The Connector has issued the call to the external system; the outcome is not yet known. |
| `confirmed` | The external system has positively proven the effect happened, by durable evidence Core can check again later. |
| `refused` | The external system, or a Core precondition, rejected the effect before it happened; no compensation is needed. |
| `failed` | The effect's outcome is negatively known: it did not happen, or it happened and then was reverted. |
| `ambiguous` | The effect's outcome cannot currently be proven either way; it fails closed (Section 8) and requires re-proof, never a default assumption. |

A Connector reaching `ambiguous` or `failed` after `attempted` MUST attempt
compensation only when a safe compensation is reachable (for example, releasing
a Lease it never should have taken); it MUST NOT silently mark the effect
`confirmed` to make a retry loop stop.

### Projection to existing journals

| Canonical state | Existing journal projection |
|---|---|
| `intended` | `activation_applies` row inserted, not yet processed; a durable `merge.successor_pending` marker. |
| `attempted` | `activation_applies.activated`; a candidate manifest published, wake not yet delivered. |
| `confirmed` | `activation_applies.verified`; `channel_trust_anchor.captured`; a merge proven reachable from the integration branch. |
| `refused` | `TrustRefused`; `PacketRefused`; `WorkspaceRefused`; `RestartRefused`. |
| `failed` | `activation_applies.rolled_back`; `lead_restart.unverified` with `claim_lost: true`. |
| `ambiguous` | `activation_applies.ambiguous`; `lead_restart.unverified` (timeout, no claim loss). |

## One read model

Console, the Coordinator, and every operator surface MUST read lifecycle State
through exactly one derived, queryable view: a projection over Core's durable
journal (events plus the entities they describe), never a private authoritative
copy maintained inside a Connector, an Agent's session memory, or a Console
cache.

- No component other than Core MUST maintain a private authoritative copy of
  lifecycle State. A component MAY cache a read-model projection for latency,
  but that cache MUST carry an explicit freshness timestamp and MUST NOT be
  treated as authoritative past its stated expiry.
- Live facts (process Health, Git state, CI state, current resource pressure)
  are QUERIED, not cached as authority. The 2026-09-06 design's freshness table
  is the canonical statement of this rule and is restated here as a hard
  requirement, not a preference:

| Class | Examples | Treatment |
|---|---|---|
| Durable fact | Assignment, Candidate SHA, Verdict, Lease transfer, Delivery | Persist once; reconcile idempotently. |
| Cheap live truth | Process Health, provider usage, Git/PR/CI state, current resource pressure | Query on demand with a freshness timestamp; never block work after expiry without an explicit conservative fallback. |
| Derived view | Dashboard status, capacity, stall summary, experiment score | Recompute from durable facts plus live truth; never itself become a second source of durable fact. |

- The current-code projection of "one read model" is `project_work_graph.
  build_graph` (the single function both the scheduler's dispatch selection and
  `work-graph show` call) generalized to the whole lifecycle: `dashboard_sources.
  py` and the operations console MUST read from the same underlying journal
  projection the Coordinator's own scheduling reads from. Two surfaces MUST
  NEVER independently derive "what can run next," "what is the current Verdict,"
  or "is this Delivery done" from two different queries that could disagree.

## Sequencing rule: facade-first / authority-second / deletion-last

Every migration toward this canonical model MUST follow this order. No step MAY
be skipped, and no step MAY be reordered, even when the migration seems obviously
safe.

1. **Facade first.** Introduce the canonical name, record, or object as a facade
   over existing behavior. The facade MUST NOT change what actually executes.
   Proof required: the facade adapts round-trip losslessly onto the existing
   mechanism (Section 14's lossless-projection rule), and the existing tests and
   existing behavior are unchanged. The current-code example is
   `role_topology.to_role_bindings`: it adapts a topology (canonical) back into
   `RoleBindingsConfig` (legacy) such that round-tripping `topology_from_legacy_
   defaults(...)` through `to_role_bindings(...)` produces bindings byte-for-byte
   identical to an untouched `RoleBindingsConfig()`'s resolution.
2. **Authority second.** Only after the facade has been proven in ORDINARY LIVE
   operation (Section 15) does new scheduling, reporting, or enforcement code
   begin to consume the canonical object as authoritative, rather than merely
   displaying it. Proof required: at least one ordinary live delivery run (not a
   ceremonial proof run) completes correctly using the canonical object as the
   decision input, with durable evidence that the legacy path would have decided
   the same way.
3. **Deletion last.** The legacy path (name, column, code path) is deleted only
   after several successful ordinary runs use the canonical object exclusively,
   and only after every consumer has been checked for a remaining dependency on
   the legacy shape. Proof required: a grep-level audit showing zero remaining
   production reads of the legacy path, plus the ordinary-run evidence from step
   2 repeated enough times that a coincidence is implausible.

A slice MUST NOT claim to complete step 2 or step 3 on the strength of a
synthetic benchmark, a unit test alone, or a single ceremonial dry run. Section
15 defines what counts as evidence for these proofs.

## Lossless compatibility projection

Every legacy record or name MUST map to exactly one canonical term, and back,
without loss. A projection that cannot be reversed exactly (a canonical read
that loses information the legacy record carried, or a legacy write that a
canonical write cannot reconstruct) is a defect in the projection, not an
acceptable simplification.

### Consolidated projection table

| Legacy / current-code term | Canonical term |
|---|---|
| Hermes (runtime) | Coordinator runtime binding |
| Claude Code (runtime) | Builder runtime adapter |
| Codex (runtime) | Reviewer runtime adapter |
| Fable (model) | Builder seat model binding |
| Sol (model) | Reviewer seat model binding |
| cmux | Environment surface adapter |
| Linear | Work Item Connector |
| GitHub | Checkout/Commit and pull-request Connector |
| Photon | restricted operator notification/command Connector |
| Orchestrator | Coordinator |
| Implementer; Fable project lead | Builder |
| Merger; Sol; Codex Merger | Reviewer |
| harness-lane lead; `harness-lead` | Validator |
| role package snapshot; `seat_package_bindings` | Seat's Role Spec Version |
| Linear issue; `admitted_issues` row | Work Item |
| lead assignment; lane occupancy | Attempt |
| subagent packet; internal work slice | Slice |
| candidate manifest at an exact frozen HEAD | Candidate |
| review verdict; corrections | Verdict |
| merge plus post-merge activation | Delivery |
| queue-complete; Linear reconcile | Completion Check |
| handoff; follow-up admission; dismissal | Remainder |
| `RestartReport`, `PacketRefused`, `TrustRefused`, `WorkspaceRefused` | Result |
| `control_operations` row; `lead_assignments` packet | Receipt |
| stall consultation; console confirmation; Photon confirmed command | Decision |
| `IssueState`; `reviews.state` | State |
| `StallDetector` diagnosis; `/healthz` | Health |
| role package content hash | Version |
| git SHA | Commit |
| `generation` column | Epoch |
| worktree lease; `lead_restart_claims` row | Lease |
| `wake_deliveries` row; channel wake | Wake |
| leased git worktree | Checkout |
| `visible_panel`; cmux pane | Panel |
| archived Codex task; archived Hermes or Claude chat session | Archived task (terminal, permanently ineligible) |

### Names preserved verbatim

The following names MUST NOT be renamed by canonical-contract adoption. This
list is illustrative, not exhaustive; the rule in Section 1 covers any name not
explicitly listed here.

**Roadmap node titles** (from `docs/roadmap/agent-orchestration.work-graph.json`,
quoted exactly):

- "INFRA-215: submit composed receipt/attribution wiring candidate"
- "INFRA-215: live adoption canary (snapshots/bindings for pre-existing seats +
  merger, restart stability)"
- "INFRA-215 Slice A: orchestrator on hermes runtime with copilot provider"
- "INFRA-215 Slice B: three ordinary PR2 candidate-to-merge trials"
- "INFRA-253: submit graph/dispatch candidate"
- "INFRA-253: visual DAG panel"
- "INFRA-250: submit Photon status/instruction candidate"
- "INFRA-250: operator-facing end-to-end iMessage exchange and deployment health"
- "Optional: read-only attribution readout by cohort"
- "INFRA-215: merged wiring candidate activated as the live runtime generation"
- "INFRA-254: config/roles.yaml desired topology with reconciliation, status and
  docs"
- "INFRA-255: only the role-owning lead registers the lead channel (child-sidecar
  registration storm, durable growth)"

**Completed historical issue titles**: every closed `INFRA-*` Linear issue title
referenced anywhere in `docs/operations/*.md` (for example INFRA-166, INFRA-171,
INFRA-172, INFRA-187, INFRA-190, INFRA-195, INFRA-197, INFRA-198, INFRA-200,
INFRA-212, INFRA-215, INFRA-217, INFRA-234, INFRA-237, INFRA-253, INFRA-254,
INFRA-256, INFRA-258, INFRA-260, INFRA-261, INFRA-262, INFRA-263, INFRA-266,
INFRA-267, INFRA-270) keeps its exact original title forever.

**Existing CLI subcommands**: `intake-poll`, `intake-ack`, `hermes-command`,
`channel-trust-recover`, `channel-trust-confirm`, `channel-trust-capture`,
`restart-stalled-lead`, `verdict-skew-recover`, `rework-lease-reconcile`,
`work-graph show`, `work-graph import`, `work-graph upsert-node`, `work-graph
upsert-edge`, `work-graph set-state`, `roles status`, `roles validate`,
`deploy-render`, `deploy-install`, `deploy-status`, `deploy-uninstall`,
`deploy-serve-enable`, `remote-auth-init`, `runtime-activate`, `photon-gateway`,
`provider-probe`, `start-lane`,
`submit-handoff`, `rotate-lead`,
`hermes-orchestrator init`, `hermes-orchestrator reconcile`, `hermes-orchestrator
status`.

**Existing table names**: `admitted_issues`, `subagent_packets`, `work_nodes`,
`work_edges`, `channel_trust_anchors`, `lead_restart_claims`,
`seat_package_bindings`, `role_package_snapshots`, `cmux_surface_bindings`,
`worker_bindings`, `work_claims`, `reviewer_channels`, `runtime_activations`,
`profile_capacity_observations`, `submitted_verdicts`, `lead_corrections`,
`control_operations`, `wake_deliveries`, `events`, `activation_applies`,
`channel_registrations`.

## Ordinary-live evidence gates

Evidence for every claim in Sections 13 through 16 MUST come from ordinary live
delivery runs. Harness does not require, and this contract does not authorize,
a ceremonial proof run, a parallel benchmark harness, or a synthetic workload
built solely to produce evidence. This restates the 2026-09-06 design's
principle 5 ("Experiment on real delivery") as a hard evidence-admissibility
rule.

### What counts as evidence

| Evidence type | Why it counts |
|---|---|
| A durable journal row (an `events` row, a `control_operations` Receipt, a `submitted_verdicts` row) | It is queryable again later, by anyone, independent of who reports it. |
| An exact Commit SHA, reachable and verified on the remote | It is independently checkable by running `git` against the remote, not merely asserted. |
| A focused, green check tied to the exact Commit under test | It proves the specific change, not "the suite passed at some point." |
| A positive correlation proof of the kind Section 8's uncertainty rule requires (for example `lead_restart.verified`'s `seat_pid`/`replacement_pid` correlation) | It rules out the specific failure mode the proof was designed to catch, not merely "nothing looked wrong." |

### What does not count as evidence

| Non-evidence | Why it fails |
|---|---|
| Terminal text, a chat transcript excerpt, or a pane screenshot with no attached durable id | Section 6 already forbids treating terminal text as a Result, Receipt, or Decision; it is equally inadmissible as evidence for a migration claim. |
| A screenshot of a dashboard or console view with no durable id visible in it | It cannot be independently re-checked later. |
| "It looked right" or "the operator confirmed it verbally" with no `Decision` record | Section 6 requires a `Decision` to carry `decision_id`, `options`, `chosen`, and `provenance`; a verbal confirmation with none of those is not admissible. |
| A single ceremonial proof run built only to produce a passing artifact | Section 15's rule name is explicit: evidence comes from ordinary live delivery, not from a run staged to pass. |

A migration step's proof requirement (Section 13) is satisfied only by evidence
of the admissible kind above.

## Program acceptance criteria

The canonical-contract program is complete when all of the following are
demonstrated and checkable:

1. This spec is adopted: it is the single normative reference for Harness
   vocabulary, cited by name in new design and planning documents.
2. Every Role, lifecycle stage, and reserved term in Sections 3, 5, and 7 is used
   consistently, with its canonical meaning, in all new code comments, docstrings,
   and Linear issue text going forward.
3. No existing file, CLI subcommand, table name, roadmap node title, or completed
   historical issue title has been renamed as a side effect of adopting this
   contract (Section 1, Section 14).
4. Every migration step taken under this contract followed facade-first,
   authority-second, deletion-last sequencing (Section 13), with the proof
   required at each step recorded durably.
5. The consolidated projection table in Section 14 remains lossless: every
   legacy record still maps to exactly one canonical term and back, with no
   residual case that projects to more than one canonical term or to none.
6. The one read model (Section 12) remains singular: no second, independently
   derived view of lifecycle State has been introduced in the dashboard,
   Console, or any Connector.
7. Every evidence claim used to justify a migration step passed the ordinary-live
   evidence gate (Section 15); no ceremonial proof run or screenshot-only claim
   was accepted as sufficient.
8. The active operational roadmap (`docs/roadmap/agent-orchestration.work-graph.
   json`) and every completed historical issue title remain exactly as they were
   before this program began.
9. The INFRA-239 operator guide derives its vocabulary and structure from this
   spec: every Role, lifecycle stage, and reserved term it uses matches this
   document's canonical meaning, and it cites this spec as its source of truth.
10. Archived-task ineligibility (Section 4) is enforced wherever continuation,
    Environment `start` and `receive`, identity, and wake delivery are
    implemented: no code path unarchives, resumes, reactivates, or rebinds an
    archived chat or task; every archived binding found in durable state is
    replaced by a fresh task under a new Epoch, started only from the exact
    durable Brief, with the archived chat preserved as evidence.

## Glossary

- **Agent**: A holder of a Seat that performs product or validation work inside
  a Role's authority contract.
- **Archived task**: A chat or task identity that has been archived. It is
  terminal and permanently ineligible for every Role and every continuation:
  never unarchived, resumed, reactivated, or rebound, and replaced only by a
  fresh task under a new Epoch started from the exact durable Brief.
- **Attempt**: One occupancy of a Work Item by one Seat generation.
- **Brief**: The only continuation input for a Run; an exact, durable
  instruction body fetched by id, never terminal text.
- **Builder**: The Role that decomposes a Work Item into Slices and integrates
  them into a Candidate; never creates a pull request or merges.
- **Candidate**: One coherent, reviewable unit of committed change at an exact
  frozen Commit.
- **Checkout**: One concrete filesystem tree at an exact Commit.
- **Coordinator**: The Role that prioritizes, admits, assigns, and escalates,
  holding no hidden lifecycle State.
- **Commit**: A git commit identity; one SHA in one repository.
- **Completion Check**: The reconciliation confirming a Work Item's queue and
  external projection agree with Delivery.
- **Connector**: The Harness component that translates typed commands into one
  external system's calls and back.
- **Console**: The Harness component that presents the one read model and
  carries operator Decisions back into Core.
- **Core**: The Harness component that owns all durable lifecycle State.
- **Decision**: An operator or authority choice with a stable id, options, a
  chosen option, and provenance.
- **Delivery**: The durable act of merging an approved Candidate plus any
  consequent runtime activation.
- **Environment**: One leased Checkout plus a supervised runtime process tree.
- **Epoch**: A monotonic generation boundary.
- **Harness**: The product and control kernel defined by this contract and the
  two prior specs it extends.
- **Health**: An observed liveness/readiness verdict, never a durable State.
- **Lease**: Exclusive, time-bounded write authority over one Checkout.
- **Panel**: One user-visible surface bound to a Role holder.
- **Receipt**: The durable acknowledgement that an exact packet was received.
- **Remainder**: The disposition of a Completion Check: `continue`, `follow_up`,
  or `dismiss`.
- **Result**: The typed outcome of one operation: `achieved`, `refused`,
  `failed`, or `ambiguous`, with reason and evidence.
- **Reviewer**: The Role that independently reviews, fixes within bounds, drives
  CI, creates the sole pull request, and merges.
- **Role**: A fixed authority contract, independent of runtime, model, or vendor.
- **Role Spec**: A Seat's immutable, content-hashed instructions, skills, goal,
  and policy snapshot.
- **Run**: The execution of one Seat against one Environment for one Brief.
- **Seat**: The durable binding of one Role to one project plus one immutable
  Role Spec.
- **Slice**: One bounded internal execution unit inside an Attempt.
- **State**: A durable lifecycle position.
- **Validator**: The Role that runs harness-lane validation and never publishes
  a product Candidate.
- **Verdict**: One Reviewer's structured judgment on exactly one Candidate SHA.
- **Version**: An immutable content-addressed revision of a Spec or config.
- **Wake**: A signal-only notification carrying no payload.
- **Work Item**: One operator-admitted unit of outcome-scoped work.

## Change log

- **1.0.1** (2026-09-08): Status line updated to record that this contract was
  reviewed and merged via PR #211 (2026-09-08). That merge is historical
  review-and-merge evidence for the prior generation, not a fresh architecture
  acceptance; INFRA-290 (re-audit through a fresh Reviewer generation 3)
  remains Todo. No content change beyond the header status line.
- **1.0.1** (2026-09-08): Reviewer correction. Adds the archived-task
  permanent-ineligibility invariant and its replacement procedure (fresh task,
  new Epoch, exact durable Brief, archived chat preserved) to the Run rules,
  Brief-only continuation, stable identity, the Environment `start` and
  `receive` preconditions, the compatibility projection, the program
  acceptance criteria, and the glossary.
- **1.0.0** (2026-09-08): Initial canonical Harness contract. Defines the five
  Harness components, the four Roles, Seat and Run, the seven-stage lifecycle
  with Remainder, the three typed outcomes, nine reserved terms, identity and
  concurrency rules, the typed Control API shape, six Environment operations,
  the common external-effect state vocabulary, the single read model, the
  facade-first sequencing rule, the lossless compatibility projection, the
  ordinary-live evidence gate, and the program acceptance criteria. Extends
  `docs/archive/specs/2026-08-26-hermes-orchestration-system-design.md` and
  `docs/superpowers/specs/2026-09-06-role-runtime-experimentation-design.md`
  without superseding either.

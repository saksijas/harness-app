# Agent-centered Harness contract

> **Adopted into `main` on 2026-09-21 under INFRA-418** from the orphaned branch
> `codex/agent-centered-design`; authored 2026-09-12 and unchanged in substance or authority.
> Two present-tense corrections were made on adoption: the host-control sentence under
> "Sessions, resources and custody" no longer cites a "6 GiB emergency group ceiling" (no such
> setting exists; the configurable bounds are the light/heavy descendant-tree RSS classification),
> and the [publication record](../plans/2026-09-12-design-publication.md) now says these documents
> were merged. Issue dispositions and the [audit](../plans/2026-09-12-harness-implementation-refactoring-audit.md)'s
> measurements stay a 2026-09-12 snapshot; adoption notes (`docs/infra-418-candidate-notes.md`)
> record what has landed since. One operator-directed amendment was made the same day: six
> sub-agents is the target occupancy whenever that much useful independent work exists (it
> previously read "never a target occupancy"), matching the INFRA-407 lead prompt.

Version: 2.0.0 design revision

Date: 2026-09-12

Status: Target design for implementation and independent review; not deployed behavior or an accepted runtime Candidate.

## Purpose and precedence

Harness gives an intelligent agent a reliable place to understand a goal, act within its authority, and continue until the result is verified. It supplies durable memory of commitments and effects, enforceable resource boundaries, and tools that make the next useful action apparent. The model supplies interpretation, decomposition, investigation, prioritization within authorized scope, and judgment.

This is the controlling **target design** for new Harness work. It supersedes conflicting architecture and future implementation requirements in the 2026-08-26 system design (`docs/archive/specs/2026-08-26-hermes-orchestration-system-design.md`) (archived, INFRA-548), [2026-09-06 role design](2026-09-06-role-runtime-experimentation-design.md), and [v1 canonical contract](2026-09-08-harness-canonical-contract.md). Those documents remain historical sources. The [migration plan](../plans/2026-09-12-agent-centered-harness-migration.md) maps every open Agent Orchestration issue and defines cutover evidence.

This revision changes plans, not live authority. Existing operator restrictions, retired identities, immutable Candidates, leases, active assignments, secrets policy, and deployed commands remain binding until their supported migration. In particular, PR2 observation remains through durable Harness state; this design does not authorize direct access to its worker tasks, panes, or processes. No historical outcome is retroactively declared accepted.

## The agent's work loop

At any point, an authorized agent should be able to answer:

1. What outcome am I responsible for, and how will we know it is achieved?
2. What is true now, what is uncertain, and where can I check?
3. What do I own, what may I do, and which constraints are binding?
4. What useful work can I do next, including while something else is waiting?
5. What already happened, what evidence can I reuse, and what changed since I last looked?

One compact orientation answers these questions. Ordinary investigation and editing use the agent's native tools within granted capabilities. Durable coordination uses a small set of typed actions. The harness neither scripts the agent's reasoning nor requires it to impersonate an operations clerk.

The measure of success is verified useful delivery per unit of human attention, model usage, machine time, and rework. Acknowledgements, wake counts, occupied slots, and activity are diagnostic signals, not progress.

## One system, with progressively deeper views

The abstractions form a navigable chain. Each object links to the reason above it and the evidence below it. An agent should rarely need to descend more than one level to resolve uncertainty.

```mermaid
flowchart TD
    A[Authorized goal and acceptance] --> B[Work and dependencies]
    B --> C[Agent choices and artifact evidence]
    C --> D[Resumable operations and commitments]
    D --> E[Capabilities and exclusive resource ownership]
    E --> F[Native sessions, processes, Git, CI and services]
    F --> G[Observed facts with provenance and freshness]
    G --> C
    G --> B
    C --> H[Verified lessons and reusable evidence]
    H --> C
```

This is an information hierarchy, not a mandate for seven services, databases, queues, or calls. Implement it in the existing service and storage. The existing Core, Agents, Environments, Connectors, and Console remain useful module names; their count is not a correctness property.

There is one authority for Harness commitments, one mechanical admission scheduler, and native authorities for external facts. A read model composes them with explicit freshness. UI, agents, CLI, and remote surfaces consume that same projection; none reconstructs lifecycle meaning independently.

## Division of responsibility

| Model judgment | Deterministic enforcement | Native authority |
| --- | --- | --- |
| Interpret an authorized outcome; propose and revise a plan | Preserve scope, policy version, accountable owner and pause boundaries | Operator decisions and admitted work contract |
| Choose useful tasks, investigate dependencies, decide whether delegation pays | Reject conflicting writers, invalid dependencies, unauthorized work and resource overcommit | Repository state and measured host pressure |
| Select tests and explain evidence sufficiency | Enforce required project gates and exact evidence applicability | Test outputs, Git commits and CI runs |
| Review correctness; propose bounded mechanical corrections | Validate Reviewer authority, immutable artifact identity and merge policy | Structured Verdict and GitHub merge facts |
| Diagnose an unusual failure and propose a remedy | Reconcile known effects, bound retries and preserve uncertainty | Provider input/turn identifiers and service receipts |
| Extract a reusable lesson | Preserve provenance, scope, expiry and policy approval | Verified outcomes and explicit decisions |

Do not translate every good heuristic into a schema or scheduler rule. Make a rule mandatory only when it protects an actual invariant or a measured recurring failure. Models can choose batching, decomposition, investigation order, context summaries, and when a further test would add information. Hard admission, host safety, identity, and external publication gates cannot depend on prompt compliance.

## Minimum durable model

Reuse existing records. The following are concepts and relationships, not instructions to create new tables for each noun.

| Concept | Durable meaning | What must not define it |
| --- | --- | --- |
| Work Item | Authorized outcome, acceptance, dependency links, current accountable Seat, status and unresolved obligations | A chat turn, process, arbitrary Slice count or Linear status alone |
| Seat | Stable project/role responsibility with current authority generation and versioned Role Spec binding | A provider task, pane, runtime process, or checkout |
| Run | A temporary execution attachment to a Seat; links provider session/turn, runtime/model, context revision and capabilities | A new Work Item or implicit transfer of write ownership |
| Artifact | Immutable output identity and producing provenance; a Candidate is an exact repository Commit plus manifest | Mutable branch name or latest chat answer |
| Operation | One durable intent toward an externally meaningful outcome; owns attempts, receipts, reconciliation and waits | A fresh identity for each retry or CLI invocation |
| Evidence | Exact claim, subject, source identity, observation time, applicability, and verified result | An unqualified success boolean |
| Lease/capability | Scoped, revocable permission, with generation fencing where exclusivity is required | Availability of a tool or a process merely existing |

Attempts, Slices, Verdicts, Delivery, Completion Checks, Briefs and Decisions remain meaningful specialized records where needed. They are not mandatory sequential ceremony for every Work Item. A research or documentation outcome can complete with its artifact and acceptance evidence; a product code delivery still requires an immutable Candidate, authorized independent Verdict, required CI/merge/activation evidence, and completion reconciliation.

Completion is a predicate over the outcome and its obligations. It is not a button that manufactures success. Work with an unresolved delivery effect, live owned work, or undispositioned in-scope requirement cannot become Done. Create a follow-up only for actual deferred work, with explicit acceptance of the deferral; do not manufacture an empty Remainder record when there is no remainder.

## Agent-facing interface

The target interface has four interaction shapes, with a small typed action catalog behind them. These names are illustrative design notation, **not available CLI commands**.

| Shape | Agent intent | Required behavior |
| --- | --- | --- |
| `orient(scope, since?)` | Understand my situation or the changes since my last view | Resolve authenticated self identity; return compact, versioned context with relevant links |
| `inspect(reference, question?)` | Drill into one fact, artifact, dependency or operation | Return evidence, source/freshness and authority limits; refresh mutable facts when needed |
| `act(action, target, inputs, expected_revision, request_key)` | Make a named commitment or request a bounded effect | Validate authority and current preconditions; atomically record intent; return a stable operation handle |
| `await(references, cursor, deadline)` | Resume when relevant information changes | Durable subscription/cursor, bounded wait, catch-up after disconnect, quiet unchanged state |

Typed actions cover existing needs such as claim/release, submit artifact, request review, submit Verdict, continue operation, checkpoint, revise authorized work, or request a decision. They must not be an unrestricted natural-language executor. Native read/edit/test tools stay available under the Seat's capability envelope; shell reads do not each need a lifecycle receipt.

The orientation's default response contains the goal and acceptance; authenticated role and scope; current Work and artifact; owned resources; fresh actionable facts and unknowns; pending operations; relevant changes; and a few useful actions with reasons. Include source links rather than repeating full histories or role packages. Start with a configurable compact context budget (initial target: about 1,500 tokens excluding explicitly requested evidence), measure it, and disclose omitted sections. Never truncate a binding constraint silently.

Actions should accept opaque returned handles and derive project, Candidate, Seat generation, dispatch digest, provider turn and lease bindings internally. Diagnostic inspection exposes these exact identities. The model should not copy a dozen derivable identifiers into each repair command. Ambiguous targets require selection; authenticated self-scoping must never guess a foreign identity.

Every operation response includes its handle, current revision, status, actual effect or refusal, evidence references, and either actionable choices or a precise wait condition. A stale revision returns the current relevant delta. A refusal explains the smallest unsatisfied predicate, which object it affects, who can change it, and whether refresh, retry, independent work, or a real decision is appropriate. No repeated instruction to retry an impossible action.

A request refused before admission has no effect and no durable operation handle. Once admitted, retries resolve the existing operation and its current state. Terminal failed/cancelled operations stay terminal; a newly authorized remediation is a linked new intent, not an invisible resurrection of the old one.

## Context, continuity and accumulating knowledge

A Brief is a generated checkpoint of authoritative context, with links to exact source records and a cursor for changes. It is sufficient to restart useful work without reading a prior conversation. It is not the only permissible source of understanding. Agents may use their own concise notes, code, docs, prior artifacts, and retrieved lessons; commitments and effects are revalidated against authority.

Fetching a Brief must not require a separate byte-for-byte echo before ordinary authorized work can begin. Bind the acknowledged assignment/context revision to the first authenticated action or return the delivery receipt automatically. Preserve explicit acknowledgement where accepting new scope or transferring custody actually requires it. A read receipt is neither comprehension nor progress.

Checkpoint at useful boundaries and before context pressure becomes material. Persist the outcome, verified progress, remaining work, rationale for significant choices, pending operation handles, known uncertainties, and relevant files. Do not persist hidden chain-of-thought. A new Run may continue the same Work and operation handles; rotating a session does not recreate Candidates, reviews or ownership.

Knowledge has three distinct levels:

| Level | Examples | Reuse rule |
| --- | --- | --- |
| Evidence | Test result, authoritative receipt, exact dependency observation | Reuse only while subject and applicability still match |
| Working notes | Hypothesis, investigation summary, tentative plan | Useful context, explicitly non-authoritative and revisable |
| Verified lesson | Known failure signature, tested remedy, project convention | Retrieve by relevance; show provenance, scope, confidence and invalidation conditions |

Use repository docs and the existing evidence/journal store first. Start with small indexed records and ordinary search; no new vector service or autonomous knowledge agent is required. Lessons link to a concrete problem, remedy, proof, applicable versions and an owner. Record a concise lesson at a meaningful result when it will prevent repeated work; do not make lesson creation a completion gate. Deduplicate and retire stale lessons. Negative results are reusable when their tested conditions match.

A successful suggestion may become a reusable playbook. Automatic execution or promotion to production policy requires explicit policy authority and appropriate evidence; two successful consultations alone do not confer that authority. Measure reduced rediscovery, context cost, and recurrence rather than volume of stored memory.

## Sessions, resources and custody

A provider session is an execution attachment. A Checkout is a durable resource. A process tree is a supervised runtime. They have different lifetimes and separate ownership records.

An idle session does not need a live process lease to understand or submit the result of work already performed. A missing process lease cannot invalidate an immutable Candidate or an otherwise authenticated structured Verdict. A write or process launch still requires its current resource capability. Builder-to-Reviewer custody transfer affects the exact checkout/writer lease; it does not erase the Builder's read-only continuity or the pending operation.

When a session survives a daemon restart, adopt its proven binding. When it is gone, resume through a new attachment only after fencing the old authority and reconciling outstanding input/effects. Never infer terminality from one timeout. Archive is explicit retirement and remains permanently ineligible. Previously retired or operator-declared-ineligible tasks stay retired. A missing panel or a partial list result is observation uncertainty, not proof that a live task should be replaced. If operator visibility is required, suspend affected new delivery while visibility is repaired or a supported replacement is authorized; do not silently revive a retired predecessor.

Replacement is one **logically atomic** operation: stage the external successor, verify it, then publish all coupled Seat/package/team bindings in one fenced transaction. A pending staged successor is not ready and cannot receive ordinary work. Failed or interrupted staging is reconciled under the same operation handle. External creation and database commit cannot literally be one transaction.

Keep one foreground Work Item and one direct writer per Builder Seat, with at most one ready successor in the current rollout. Delegation is bounded by disjoint files/dependencies, available resources, expected benefit, and integration cost. Six is the default sub-agent ceiling and the target occupancy whenever that much useful independent work exists; idle slots beside ready independent work are a fault. Never create fake work, or split work finer than its integration cost justifies, to reach it. Re-evaluate already authorized ready work after meaningful changes and before waiting. The model selects useful decomposition and priority within policy; the scheduler mechanically admits or queues that choice without a second planning agent.

Host controls enforce descendant-tree accounting, one heavy Node/TypeScript verification group and configured pressure thresholds. The existing configurable light/heavy descendant-tree RSS classification bounds only label evidence rows; admission serialisation is what is enforced. Preserve the current worker limit and cleanup requirements in INFRA-296. Allocation, permits, queued admission and full-tree cleanup use real production launch boundaries, not advisory prompt text.

Managed worktrees belong under the configured state root and enter durable ownership inventory at allocation. Reclamation is bounded and guarded by current identity, no live owners, retention policy, clean or safely checkpointed state, and proven remote recoverability. Preserve active runtime, rollback generations, review and dirty/unverified trees. Read-only orientation never acquires a writer lease merely to be able to answer a question.

## Operations, effects and honest recovery

An operation separates **intent**, **execution attempts**, and **evidence of outcome**. One request key and semantic input digest resolve to one operation; reusing that key with different inputs refuses. Repeated requests return its current state, not a permanently cached transient refusal.

Minimal operation statuses are `pending`, `running`, `waiting`, `uncertain`, `succeeded`, `failed`, and `cancelled`. These describe the logical operation. Provider-specific transport states remain adapter detail. `waiting` names a prerequisite/subscription; `uncertain` means an effect may have occurred and must be reconciled before repeating it. A retryable condition can advance the same operation when its prerequisite changes; an attempt failure is not automatically final operation failure. Cancellation revokes future work, reconciles in-flight effects, and does not pretend to undo completed external changes.

The execution pattern is: record intent and transactional outbox; claim with generation fencing; call the native adapter; verify by native evidence; atomically commit receipt plus the consequent Harness transition. After a crash, query using the same operation/effect identity before considering a resend. Keep local commits exactly once through transactions and deduplication. For external effects, use provider idempotency or authoritative lookup where supported; otherwise retain uncertainty and require a bounded decision. Do not promise universal exactly-once delivery across external systems.

Transport admission, execution completion, semantic result, and delivery settlement are different facts. A complete provider transcript can prove an exact input was admitted or a turn ended if the adapter verifies source, identity and completeness. It cannot manufacture a Reviewer's judgment. Conversely, an authenticated structured Verdict with complete producing authority is not invalid merely because the harness missed a transport receipt: reconcile the exact admission evidence and accept the result atomically when all predicates hold. Missing provenance is not repaired by inferring authorship from prose. Immutable partial records require an append-only correction/successor with proven attribution, preserving the original.

A recovered input can need a new continuation turn without needing a new Candidate or review. Track that continuation attempt under the same logical operation, with its own dispatch identity. Do not deliberately label a normally completed turn as failed merely to make it eligible for retry. The existing INFRA-314/316/317 transitions remain narrow incident bridges until this path is reviewed and proven.

An absent PR followed by its appearance at the same SHA should resume settlement automatically. A missing owner adapter should fail capability preflight before input delivery, with a clear repair path. An uncertain old publication should block only its exact conflicting Candidate/branch or resource, not every future review in a project. Expired caches trigger refresh, not permanent quarantine. Unaffected reads, reasoning, tests, and unrelated authorized work remain available.

## Evidence, validation and review

Attach evidence to artifacts and operations once. Verification reuse matches repository, exact SHA, clean-worktree state, command/configuration, dependency/toolchain identity, relevant environment and runtime/package generation. Changing any material input invalidates applicability. Mutable external facts have observation times and refresh predicates; a previous green CI run does not prove a different head is green.

Use focused regression first, then impact-selected tests plus the project safety map. Preserve INFRA-315's one authoritative full-suite gate per final Candidate SHA; reviewers reuse matching evidence. A Reviewer fix creates a transparent new Commit and invalidates SHA-bound gates. No overlapping broad suites. Independent review means independent judgment and appropriate verification, not repeating every command already proven on the same inputs.

Reviewer mechanical fixes are bounded by authority and semantic ambiguity, not line count. Preserve submitted Candidate identity separately from the final reviewed head. Product intent, architecture, schema/data changes and ambiguous broad rewrites return to the Builder or decision owner. Models explain the classification; required gates and exclusive ownership remain enforceable.

A reported success must name the achieved predicate and evidence. A delivery includes the project-required merge, CI, activation and external projection checks; one successful local unit test cannot establish end-to-end readiness. Unknown or insufficient evidence remains visible. Document-only changes receive documentation checks, not invented runtime acceptance.

## Observability and human control

The primary surface, for both agent and operator, is goal → current work → evidence → next action. The web Console can remain the primary visual surface; terminal and agent views are compact projections of the same revision. The work graph shows authorized scope, dependencies, current owners, eligibility and concrete parked reasons, with freshness. It is not a second scheduler.

A view carries a Harness snapshot revision plus each native source's observation time/version. It does not pretend that SQLite, GitHub and a provider share an atomic snapshot. A consequential action refreshes its relevant native preconditions and revalidates the Harness revision; unrelated stale observations do not invalidate the entire view.

Use durable cursors, subscriptions and a bounded deterministic watchdog. Wake a model for an actionable change, overdue unresolved transition, or genuine decision. Healthy unchanged states cost no model turn and emit no notification. When a model is already running, accumulate/coalesce events into the next delta; do not interrupt for routine acknowledgements. Watchdog catch-up must not lose an event arriving between observation and subscription.

Routine known repairs execute through their owning operation. The Coordinator receives unresolved interpretation or cross-work choices, not every receipt. A decision request contains the concrete question, current evidence, scope of authority, recommended option, consequences, and useful work that can continue meanwhile. Reuse standing authorization. Do not require a human to relay messages or repeatedly approve the same bounded recovery.

Keep the local/remote boundary: restricted authenticated phone/Photon commands, no credential or unrestricted shell exposure, and no public ingress introduced by this design. External messages still require their configured authorization. Logs and lessons are sanitized; provider-native identifiers appear only where needed for authorized diagnosis.

## Alternatives and tradeoffs

| Approach | Advantage | Cost and decision |
| --- | --- | --- |
| Let agents coordinate entirely through chat and native tools | Very little initial infrastructure; flexible reasoning | Cannot reliably fence concurrent writers, recover uncertain effects or enforce host limits. Reject as the authority model. |
| Universal workflow engine with mandatory stages, comprehensive schemas and repair commands | Explicit local rules and extensive audit detail | Protocol progress can become a prerequisite for recognizing real progress; creates combinations of dead ends. Reject as the target. |
| Small safety core, model-led work, resumable operations and linked evidence | Keeps reasoning flexible while making commitments and effects reliable | Requires careful identity/effect adapters and a disciplined migration. Chosen approach; prove production composition before widening it. |

The chosen design does not remove difficult distributed-system boundaries. It confines them to a small number of owned implementations. More discretion can produce poor decomposition or insufficient investigation; independent review, bounded resources, explicit acceptance and measured outcomes contain that risk. A compact view can hide necessary detail; link every claim and make truncation/freshness explicit. Reused knowledge can be stale; applicability and revalidation are part of reuse.

## Intentional deletions and changed requirements

| Earlier requirement | Replacement |
| --- | --- |
| Exactly five components and seven mandatory sequential stages | Module boundaries by authority; outcome-specific obligations with optional execution records |
| Full reversible projection of every old name/shape before useful change | Preserve evidence and identities; adapt only consumers touched by a proven vertical change |
| Brief is the only permitted continuation input; manual fetch plus ACK | Sufficient generated checkpoint, optional contextual notes, automatic delivery binding, fresh authority checks |
| Environment is checkout plus live process and their shared lease lifetime | Separate persistent work, session attachment, checkout custody and process ownership |
| Every retry returns the original Result, including temporary refusal | Stable operation identity whose current state progresses through reconciliation |
| A normal completed turn must become stalled before useful continuation | Separate continuation attempt under the same logical operation |
| Every transient observation failure or invisible panel is terminal | Refresh observation, suspend only affected effects, preserve explicit retirement |
| Fill a configured Slice ceiling with invented or over-split work | Fill the ceiling with useful independent work whenever it exists; never invent or over-split work to reach it |
| Determinize all agent behavior as policy; promote remedies after two consultations | Enforce safety bounds; leave judgment to models; approve production policy deliberately |
| New receipt or follow-up ceremony for every no-op | Record meaningful commitments/effects and actual remaining obligations |
| Architecture facade across the whole system first, deletion indefinitely last | One vertical capability at a time with consumer inventory, cutover proof and named deletion gate |

No completed issue title, existing command, table, roadmap node, Candidate or historical evidence is renamed merely to adopt this vocabulary. Existing commands may be retired only through the migration's explicit consumer and compatibility gates.

## Acceptance and evidence sources

Acceptance belongs to the [migration plan](../plans/2026-09-12-agent-centered-harness-migration.md), including the complete issue disposition map. The first proof is ordinary work that starts from one orientation, survives transport/receipt skew and restart, reuses valid evidence, settles without operator relay, and does not add a new recovery command for each encountered state.

Design inputs: [Agent Orchestration project](https://linear.app/jo-solutions/project/agent-orchestration-122a2fd8fb31), [Harness Architecture initiative](https://linear.app/jo-solutions/initiative/harness-architecture-d5493a438b45), all 28 open project issues inspected on 2026-09-12, the three predecessor specs, and the active implementation plans. Specific motivating cases include [INFRA-316](https://linear.app/jo-solutions/issue/INFRA-316), [INFRA-317](https://linear.app/jo-solutions/issue/INFRA-317), [INFRA-277](https://linear.app/jo-solutions/issue/INFRA-277), [INFRA-288](https://linear.app/jo-solutions/issue/INFRA-288), [INFRA-292](https://linear.app/jo-solutions/issue/INFRA-292), [INFRA-296](https://linear.app/jo-solutions/issue/INFRA-296) and [INFRA-315](https://linear.app/jo-solutions/issue/INFRA-315). These are evidence of concrete failure modes and requirements, not proof that the replacement is implemented.

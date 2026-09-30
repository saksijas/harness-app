# Harness implementation refactoring audit

Date: 2026-09-12

Scope: Read-only implementation review supporting the [agent-centered contract](../specs/2026-09-12-agent-centered-harness-contract.md) and [migration plan](2026-09-12-agent-centered-harness-migration.md). No runtime source, live state, or active Candidate was modified.

## Snapshot and conclusion

Remote `main` was checked with `git ls-remote` and matched `f8f44c9370fbbd00125047547d3d4ec37379b554`. File links and function line numbers below refer to that snapshot. The local `runtimes/ACTIVE` pointer named `6189f77479fb2734c07aad1305d0569e14b087a1`; its additional INFRA-316/317 source was also inspected. An active pointer establishes the selected artifact, not runtime health or independent acceptance.

The main Python package contains 151 Python files and 150,788 physical lines, including comments and blank lines. `cli.py` has 14,800 lines; `cells.py` 5,809; `reviews.py` 5,699; `codex_merger.py` 5,280; and `merger_turns.py` 3,983. These are navigation measurements, not claims that those lines are unnecessary. More significant is that one review continuation crosses several independently interpreted state machines and adapter capabilities.

The most useful refactor is to complete authority consolidation already begun in this codebase. Reuse `WorkClaims`, `WorkerBindings`, the existing transactional journal, `Verifier`, and `graph_snapshot`. Do not put another universal facade around every existing service. Move one complete behavior behind its existing rightful owner, update its consumers, and remove the duplicate interpretation.

## Ranked refactoring opportunities

### R1. Compose one usable Reviewer owner capability

**Evidence:** [merge_flow.py](../../../src/hermes_orchestrator/merge_flow.py), `build_merge_flow`, lines 469–516, independently configures `rpc_factory` from `owner_control_command()` and `owner_start` from the Desktop IPC socket. [codex_queue.py](../../../src/hermes_orchestrator/codex_queue.py), `deliver`, line 792, refuses admission when `rpc_factory` is absent, while `owner_endpoint_available`, line 1605, returns true when either start or RPC capability exists. [merger_turns.py](../../../src/hermes_orchestrator/merger_turns.py), `_owner_endpoint_blocked_reason`, line 1610, consumes the broader availability predicate.

**Consequence:** The system can correctly report that an owner start endpoint exists while still being unable to prove admission. Each local component is defensible; their composed promise is incomplete. The September 12 retry's `admission_unprovable` result is consistent with this exact split. This review does not claim that every configured deployment hits it.

**Refactor:** Build one narrowly typed Reviewer owner adapter that advertises the capabilities the complete operation needs: exact task observation, input submission/start, admission proof, and completion observation. Reject unsupported combinations during preflight. A start-only capability must not advertise a usable review operation. Keep Desktop ownership and identity checks; no stdio fallback that steals the task.

**Delete after proof:** Independent availability decisions and repeated fallback selection inside delivery/retry callers. Reuse the current native IPC/RPC implementations behind the one owner boundary.

**Verification:** Instantiate `build_merge_flow` using production capability discovery and fake native I/O only. Cover IPC-only, RPC-only, complete owner, unavailable owner, and receipt-loss shapes through ordinary delivery and retry. Many [test_codex_queue.py](../../../tests/test_codex_queue.py) fixtures explicitly inject `rpc_factory`; they test adapter logic but cannot alone prove production assembly. Existing composition tests remain valuable and should be extended, not replaced.

**Plan owner:** INFRA-318 is the newly recorded narrow production repair; reuse it under INFRA-282 with INFRA-283/280, migration M1. Incident bridges INFRA-314/316/317 retain their bounded scope. Do not implement a competing admission path.

### R2. Make review continuation one operation, not a chain of repair classifications

**Evidence:** [codex_queue.py](../../../src/hermes_orchestrator/codex_queue.py) has separate `deliver` (652–1226) and `deliver_ci_repair` (1228–1598) implementations of receipt-before-send, downstream proof, start and commit. [merger_turns.py](../../../src/hermes_orchestrator/merger_turns.py) separately handles orphaned submissions, settled/superseded wakes, stalled wakes, duplicate submissions and settlement. [reviews.py](../../../src/hermes_orchestrator/reviews.py) owns further acceptance, merge, lease, outcome and projection reconciliation.

The active repair branch adds `PendingWakeAdmissions.reconcile` and `CompletedTurnStalls.release`. Relative to main, INFRA-316/317 add 3,688 lines across nine files, including 1,776 test lines, 145 documentation lines and 1,767 source lines. The repair modules themselves are 541 and 670 lines. This is evidence of the integration burden of two exceptional transitions, not a license to remove their safety checks.

**Refactor:** Anchor review intent to its exact Candidate/Reviewer binding and expose one continuation entry point. It loads an explicit snapshot of admission, execution, submitted result and settlement facts; decides the next bounded action; performs the effect; and commits evidence. A finished turn without a Verdict may request a new continuation attempt under the same operation. It need not first masquerade as a stalled turn. Candidate and CI-repair delivery share the proven transport primitive while keeping different semantic eligibility predicates.

**Delete after proof:** Repeated dispatch/claim/probe scaffolding and one-off incident commands whose historical rows have been reconciled. Preserve specialized domain checks and immutable receipts. Do not generalize this into a workflow language or move all states into a single meaningless status column.

**Verification:** Crash before/after dispatch receipt, send, admission proof, result submission and settlement; completed turn with lost receipt; changed prerequisites at unchanged SHA; duplicate and concurrent continuation; unavailable/partial native evidence; retired generation; no duplicate external input or accepted result. Test the composed production service. Add ordinary live evidence before retiring a bridge.

**Plan owner:** INFRA-280/283/277/292, M1–M2.

### R3. Resolve authenticated Seat identity independently of checkout custody

**Evidence:** [lead_children.py](../../../src/hermes_orchestrator/lead_children.py), `bound_seat_at_explained`, line 240, resolves surface bindings, falls back through process-lease cwd, and proves a trust anchor. [cli.py](../../../src/hermes_orchestrator/cli.py), `_work_context`, line 9849, adds canonical session and staged-handoff permit logic. [channel_reconnect.py](../../../src/hermes_orchestrator/channel_reconnect.py), `durable_lead_cwds`, line 521, permits the newest lead process cwd plus live `fable` writer worktree paths. Channel restore/recovery and capacity observation consume this locator.

**Consequence:** A legitimate session's discoverability is coupled to temporary process records and who currently writes the checkout. A custody transfer or missing launch association can remove the only acceptable location without changing the agent's logical responsibility. Relaxing the cwd comparison alone would weaken proof and is not the proposed fix.

**Refactor:** Resolve one immutable, authenticated Seat/Run context at each tool boundary using recorded launch/session authority. Carry it into services. Maintain checkout capabilities separately and require them only for resource-specific effects. Bind durable launch cwd and native process identity at launch/adoption, rather than reconstructing them from whichever issue still has a Builder lease. Keep provisional successor authority explicit and narrowly scoped.

**Delete after proof:** Repeated session/cell/assignment inference in CLI, hooks and recovery callers; obsolete assignment-based identity fallbacks after their migration inventory is empty.

**Verification:** Same legitimate session before/after Reviewer custody transfer; daemon restart with surviving session; absent process association requiring supported repair; foreign session with same cwd; retired/staged generation; read context versus write capability; no disclosure of another Seat's work. INFRA-275's explicit-session open-stdin regression remains a small independent fix.

**Plan owner:** INFRA-319 is the newly recorded narrow workspace-authority repair; reuse it under INFRA-281/282/288/289/275, M1. Preserve its exact-seat supported reconciliation and do not create a competing identity registry.

### R4. Finish the separation of ownership from assignment delivery

**Evidence:** [work_claims.py](../../../src/hermes_orchestrator/work_claims.py) already explicitly separates `WorkClaims` and `WorkerBindings` from packet delivery. Yet [cli.py](../../../src/hermes_orchestrator/cli.py), `continue_work`, line 5906, queries claims directly and falls back to assignments when no claim row exists. [work_context.py](../../../src/hermes_orchestrator/work_context.py), line 373, still enumerates work through live assignment rows. [cells.py](../../../src/hermes_orchestrator/cells.py) owns activation, dispatch and worker transfer; [project_teams.py](../../../src/hermes_orchestrator/project_teams.py) has separate team reconciliation. INFRA-288/293 document actual duplicate-claim/provenance consequences.

**Refactor:** Use existing claim/binding services for ownership, keep assignments as delivery revisions, and compose foreground claim, writer lease and package binding changes in one transaction. Explicitly distinguish the foreground claim from optional child claims. Make consumers ask the owner service instead of repeating SQL state predicates. Resolve provenance contradictions before authority cutover; preserve immutable partial Candidates rather than silently filling their fields.

**Delete after proof:** Legacy assignment-as-ownership branches and duplicate write entry points after an inventory proves no unmigrated owner remains. Do not rewrite old migrations or delete history to make that inventory pass.

**Verification:** Pause versus dispatch, concurrent targets, dirty foreground hold, child concurrency, lease transfer, generation replacement and immutable provenance. A display may temporarily lag but no mutation may admit a second conflicting owner.

**Plan owner:** INFRA-280/281/288/293/289, M1–M2.

### R5. Parse a Verdict once; retain original input separately

**Evidence:** [merger_turns.py](../../../src/hermes_orchestrator/merger_turns.py), lines 121–213, defines `_settlement_ready_verdict_json`, `_original_label_verdict_json`, and `_normalize_verdict_json_best_effort`. Their docstrings describe stripping marker fields so a strict parser accepts its own persisted output, rebuilding the original label for duplicate comparison, and duplicating normalization before validation. [verdicts.py](../../../src/hermes_orchestrator/verdicts.py) owns the actual Verdict parser.

**Refactor:** Define one validated internal Verdict representation with durable outcome, original label, reviewer-fix metadata and schema version. Parse the submitted wire document once; store original bytes/digest for provenance and a canonical semantic representation for replay. Settlement consumes the typed representation rather than treating a stored record as fresh wire input. Keep a versioned legacy decoder at the storage boundary.

**Delete after proof:** Three-way strip/reconstruct/re-normalize round trips and their duplicated label mapping. This is a bounded refactor that can precede broader operation consolidation.

**Verification:** Every currently accepted label; reviewer-fix marker; invalid fields; equivalent retry versus conflicting payload; old stored envelopes; recovery after restart. Preserve exact historical submitted identity and current strict rejection behavior.

**Plan owner:** INFRA-280/283, M2. No separate framework or new policy required.

### R6. Make CLI handlers thin callers of complete service operations

**Evidence:** [cli.py](../../../src/hermes_orchestrator/cli.py) includes a 1,665-line parser, a 2,897-line `main`, an 885-line `_hermes_handlers`, nested lifecycle operations, direct database queries and production collaborator construction. `continue_work` and `retry` combine authorization, lifecycle selection, effect dispatch and metrics. [runtime.py](../../../src/hermes_orchestrator/runtime.py), `open_runtime`, lines 1184–2212, and [merge_flow.py](../../../src/hermes_orchestrator/merge_flow.py), `build_merge_flow`, lines 324–793, provide existing composition roots.

**Refactor:** Move each migrated operation into its owning service so CLI, daemon and remote commands call the same behavior. Keep argument parsing and rendering at the edge. Construct native adapters once in an explicit composition function per actual subsystem. Start with review continuation and authenticated orientation, where this removes demonstrated divergence.

**Delete after proof:** Duplicated orchestration in command branches. Do not simply divide `cli.py` into dozens of one-function files or invent a dependency-injection framework; neither reduces semantic complexity.

**Verification:** CLI and daemon entry points applied to the same fixture yield the same transition/evidence/refusal. Native I/O is fake, service composition is real. Preserve existing command compatibility until callers migrate.

**Plan owner:** INFRA-280/282/283, alongside M1–M2 vertical work.

### R7. Finish one eligibility projection and expose deltas

**Evidence:** [scheduler.py](../../../src/hermes_orchestrator/scheduler.py), `graph_snapshot`, line 414, and `select_dispatch`, line 282, already provide shared graph/selection behavior used by the dashboard. [work_context.py](../../../src/hermes_orchestrator/work_context.py), lines 452–558, separately derives `ready_backlog`, released packets, capacity and `wait_reason`, then adds graph-derived `dispatch`. Graph failures become `None` through a broad catch. [dashboard_sources.py](../../../src/hermes_orchestrator/dashboard_sources.py) also retains independent issue-summary queries alongside its graph projection.

**Refactor:** Have the shared snapshot return eligibility and reasons, with clearly distinct dependency-ready and effect-admissible states. Orientation, graph and summaries consume those facts; native resource facts retain freshness. Add an event cursor and compact delta to the existing context response. Return a typed unknown reason when part of the view is unavailable. Do not persist a second readiness flag solely for presentation.

**Delete after proof:** Redundant readiness calculations and catch-all loss of diagnostic information. Keep a fallback only for an explicitly supported unmigrated schema, with a retirement condition.

**Verification:** Graph, orientation and dispatch agree for the same revision under file conflict, stale resource observation, pause, dependency cycle and missing graph data. Catch up correctly when an event arrives between read and subscription. No extra model turn for unchanged state.

**Plan owner:** INFRA-284/253/313, M3. INFRA-253's current evidence-only audit remains evidence-only; implementation work belongs to its owning migration issues.

### R8. Reuse verification machinery and existing knowledge stores

**Evidence:** [verifier.py](../../../src/hermes_orchestrator/verifier.py) already has signed receipts, measured tree/dirty/dependency/runner bindings, `find_fresh` (414), and `validate_for_tree` (456). Its current context is tree-based, so INFRA-315's exact Candidate-SHA/runtime/package requirements are not satisfied by merely renaming the receipt. [stalls.py](../../../src/hermes_orchestrator/stalls.py) already has versioned playbooks, consultations, approvals, evidence predicates and recorded execution results.

**Refactor:** Extend the existing verifier's applicability record for the required final Candidate gate and make reuse the ordinary path before scheduling tests. Preserve the distinction between evidence reuse and authority to skip a required gate. Add concise evidence-backed lessons and scope/invalidation metadata to existing docs/evidence/playbooks; keep non-authoritative investigation notes separate. Simplify fixed consultation-count behavior only through explicit policy revision.

**Delete after proof:** Repeated matching test runs and redundant report generation. Do not add a custom dependency graph, vector service, telemetry store or second policy engine. Native/project tooling should perform impact selection.

**Verification:** Valid reuse; invalidation for changed SHA/toolchain/config/runtime/package/dirty state; unknown-baseline fallback; one heavy suite at a time; stale lesson rejected; a useful verified remedy recovered without replaying an entire incident transcript.

**Plan owner:** INFRA-315/296/281/285, M3–M4.

## What to retain

Keep SQLite transactions, uniqueness/CAS checks, immutable Candidate and Verdict evidence, explicit authorization, native owner control, mandatory project gates, scoped credential handling, host-wide resource permits, and guarded worktree reclamation. Their removal would save code by removing required behavior. Keep the existing small graph and verifier implementations where sufficient. No evidence in this audit justifies a database replacement, distributed event bus, rewrite, or universal agent protocol.

Incident comments often document real races and rejected unsafe shortcuts. Move duplicated historical explanation into linked tests/design when touching a behavior, but do not count deletion of comments as architectural improvement. Physical line count is secondary to fewer authorities, fewer production branches, fewer independent predicates and less agent interaction.

## Execution and measurement

Start with R1/R3 and the R2 continuation path, while preserving ongoing incident custody. R4 closes conflicting ownership; R5 is a bounded simplification inside the same review boundary. R6 happens as these operations move, not as a standalone file-shuffling program. R7/R8 then reduce context and verification overhead. The [migration plan](2026-09-12-agent-centered-harness-migration.md) defines dependencies and live exit gates.

For each refactor, record the eliminated production paths, consumer inventory, retained invariants, meaningful behavioral tests, and ordinary-run evidence. Measure tool calls needed for orientation/recovery, number of identifiers the agent must supply, redundant test runs, control-only model turns, end-to-end latency, human interventions and resource peaks. Estimate line/dependency savings only after the proposed extraction/deletion diff exists; this audit does not invent a net deletion number.

The audit establishes source-level opportunities and composition gaps. It did not execute a live recovery, run runtime tests, certify all paths, or prove the future design. Those remain implementation acceptance work.

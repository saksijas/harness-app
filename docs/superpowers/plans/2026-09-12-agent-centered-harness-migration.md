# Agent-centered Harness migration plan

Date: 2026-09-12

Status: Revised implementation plan; no runtime refactor, activation or acceptance is claimed.

Target: [Agent-centered Harness contract v2](../specs/2026-09-12-agent-centered-harness-contract.md)

Implementation evidence: [Refactoring audit R1–R8](2026-09-12-harness-implementation-refactoring-audit.md)

Linear: [Agent Orchestration](https://linear.app/jo-solutions/project/agent-orchestration-122a2fd8fb31), [Harness Architecture](https://linear.app/jo-solutions/initiative/harness-architecture-d5493a438b45)

## Result to deliver

An agent starts with one compact orientation, acts through native tools and a small typed control surface, and follows stable operation handles through waiting, recovery and completion. The harness derives identity and receipts, preserves exact authority, reuses valid evidence, and wakes a model only when useful reasoning is needed. Ordinary work no longer requires an operator to repair each combination of transport and lifecycle state.

The migration is successful when this reduces interaction and resource cost while preserving correct outcomes. Moving code into new files, adding neutral names, increasing utilization, or passing isolated mocks is not success.

## Authority and preservation

These phases revise future implementation scope. They do not dispatch work, change issue status, release paused packets, replace any Seat, alter the active runtime, or authorize access to protected PR2 workers. Existing managed Builder/Reviewer custody and incident-specific prerequisite/approval restrictions continue. Never edit an immutable Reviewer-owned Candidate as part of this migration.

Use the current eligible authority at execution time; historical generation numbers and the September 12 runtime pointer are evidence, not perpetual targets. Preserve INFRA-279 history and known ineligible predecessors. Do not reinterpret design publication as a runtime acceptance Verdict.

Archive evidence and completed issue titles remain unchanged. The active operational work-graph JSON is not rewritten by this documentation change: its state must follow supported transitions. The matrix below changes planning scope without manufacturing runtime readiness or terminal state.

## M0. Stabilize and establish the baseline

**Owners:** INFRA-290 for successor architecture review; existing owners of INFRA-314/316/317/318/319, INFRA-298/296 and INFRA-241 for their bounded work. INFRA-318/319 were added to the project during this review and are included in the final 28-issue disposition.

1. Inventory exact live operations, immutable artifacts, active claims, pending receipts, retired identities and current deployed capabilities using supported read boundaries. Preserve the original incident records.
2. Finish only the currently necessary narrow recovery through the existing authorized path. Do not retarget an occupied/dirty Builder to implement the new architecture. Do not create another repair issue merely to label a state the same operation should reconcile.
3. Review v2, this plan and the implementation audit through INFRA-290's successor design gate. Resolve contradictory future requirements explicitly; no blanket reproduction of v1's mandatory ceremony.
4. Establish an ordinary-work baseline using existing journal/evidence: model turns spent only on control, tool calls to orient/recover, copied identity fields, repeated tests, end-to-end phase durations, resource peaks and human interventions. Unknown data stays unknown.

**Exit:** The next implementation lane is safely available and its exact producing/reviewing authority is known. The design has an independent review before new behavior receives production authority. Narrow incident fixes need not wait for a universal architecture facade; their own existing acceptance still applies.

**Do not broaden:** INFRA-314/316/317 are incident bridges, not three parallel general recovery frameworks. INFRA-241 remains one build-invocation fix. INFRA-298/296 keep their explicitly ordered stale-packet/predecessor guards until evidence resolves them.

## M1. Deliver one usable orientation and review continuation

**Owners:** INFRA-280/281/282/283, with INFRA-275/288/289/293's required identity and safety behavior. **Audit:** R1–R4 and R6.

1. Resolve an authenticated Seat/Run context once at the tool boundary. Separate read/continuation authority from checkout writer and live-process capabilities. Fix explicit-session stdin independently.
2. Compose a Reviewer owner adapter whose capability contract includes native start, exact admission evidence and completion observation. Test production composition, including partial capabilities, before sending work.
3. Return a compact orientation containing the authorized goal, ownership, facts with provenance/freshness, pending operations, useful choices and links. Reuse existing work-context; do not build a new global read service first.
4. Expose one resumable review operation over existing records. Derive exact Candidate/Seat/lease/dispatch identities internally. Reconcile already-admitted input before considering resend. Separate semantic result from transport receipt and continuation attempts.
5. Keep the exact protected boundary checks: singular foreground writer, pause, complete producing provenance, retired-generation fencing and valid Reviewer authority. Reuse supported claim/binding services; do not remove gates to make the happy path pass.

**Exit:** One ordinary admitted Candidate reaches review and settlement through the composed path with no manual identifier assembly or operator relay. Deterministic tests cover receipt loss, completed-turn continuation, daemon restart, unavailable/partial owner capability, checkout custody transfer, stale generation and concurrent replay. The same Work/operation survives. A pending wake without proven admission is reported incomplete.

**Scope limit:** Prove the actual deployed Builder/Reviewer path first. INFRA-318 supplies the owner-only admission repair; INFRA-319 supplies the missing seat-owned workspace authority. Integrate and reuse those repairs rather than commissioning competing versions. No prerequisite to port all three runtime adapters, invent a generic object schema, or project every historical field bidirectionally.

## M2. Collapse duplicate semantics and finish the authority cutover

**Owners:** INFRA-280/283/277/292/246. **Audit:** R2/R4/R5/R6.

1. Parse Verdict wire input once into a versioned internal representation; retain original input identity. Settlement and replay use that representation, with a legacy decoder at the storage boundary.
2. Move the migrated operation out of CLI/daemon orchestration into its owning service. Both entry points call it. Consolidate repeated receipt/claim/probe code where the guarantees match; keep Candidate and CI-repair semantic predicates explicit.
3. Resume the same delivery when an external prerequisite appears. An uncertain effect blocks only its conflicting owner/resource scope. Keep exact native evidence for superseded-equivalent publication.
4. Compose claim/lease/package updates in one transaction and publish only fully ready successor authority after external staging is verified. Inventory assignment-as-ownership fallbacks and remove each after its active consumers and legacy rows have migrated.
5. Make completion evaluate actual outcome obligations. Do not require unused Slice/Attempt/no-op Remainder ceremony; do not drop real unresolved work. Preserve required product-code review, CI, merge, activation and projection evidence.

**Exit:** An unchanged-SHA prerequisite arrival, Reviewer mechanical fix, session replacement and retry-after-crash use the same operation without duplicate ownership, effects or acceptance. Original Candidate and Verdict history remain immutable. CLI/daemon behavior agrees on the same fixture and revision. No second writer remains for a cut-over transition.

## M3. Reduce control turns, context, test and host cost

**Owners:** INFRA-284/313/315/296/298/273/242. INFRA-253 continues its existing evidence-only audit. **Audit:** R7/R8.

1. Make orientation, graph, CLI and dashboard share eligibility and reasons. Distinguish dependency-ready work from work that can actually acquire resources. Expose partial/unknown state and a durable change cursor.
2. Register event subscriptions atomically with a cursor/catch-up strategy. Coalesce while an agent is working. Known operation continuations run mechanically; wake the Coordinator for actionable judgment or overdue unresolved work. Preserve stage coverage without one model turn per ACK.
3. Reuse verification before launch. Extend existing Verifier applicability rather than add a parallel store. Apply impact selection plus mandatory safety coverage; retain one full authoritative gate per final Candidate SHA and the uncertain-baseline fallback.
4. Put all heavy managed launches through enforced descendant-tree/host-pressure admission. Preserve one heavy Node/TypeScript group and configurable thresholds. The existing configurable light/heavy descendant-tree RSS classification bounds only label evidence rows; admission serialisation is what is enforced. Queue under existing operation/permit identity and clean up the entire tree.
5. Use one ownership/retention inventory for state-root worktrees and immutable runtime GC. Keep live, active, rollback, review, dirty/unverified and held artifacts. Migrate runtime scratch paths with verified references; never sweep user work.

**Exit:** Unchanged healthy state invokes no model turn. Events arriving between observation and subscription are not lost. Required verification is run once for matching final inputs and reused across Seats. Heavy process trees cannot overlap in the guarded class and are reaped after completion/interruption. Reclamation is safe under identity/path/activation races.

**Scope limit:** No new telemetry service, vector database, custom build graph or scheduler. Preserve the existing user-visible approved work graph and auto-refill evidence; no synthetic work to improve utilization or close INFRA-253.

## M4. Make useful learning cumulative

**Owners:** INFRA-281/285 and existing role-package/policy work. **Audit:** R8.

1. Generate sufficient checkpoints from authoritative context and let the agent attach concise working notes and rationale. Future Runs fetch relevant code/docs/lessons on demand; no chain-of-thought logging.
2. Reuse existing evidence, repository docs and playbooks for verified lessons. Each lesson names its situation, evidence, applicable versions, failure/expiry conditions and ownership. Deduplicate and retire stale entries.
3. Keep lessons advisory unless explicitly approved as automation policy. Replace fixed consultation-count ceremony only under a deliberate policy revision; do not silently expand authority.
4. Compare at least two configured role/policy variants on ordinary work with runtime/model/package/policy/Commit attribution. Change one primary variable or explicitly name a bundled treatment. Record workload differences and limitations.

**Exit:** A fresh authorized Run resumes useful work from its Brief plus optional linked context without a prior transcript; a previously solved problem reuses a relevant verified lesson/evidence; a stale lesson is rejected. Repeated ordinary results support a retention decision without weakening review, resources or authority.

## M5. Remove superseded paths and prove the whole loop

**Owner:** INFRA-285; INFRA-286 supplies ordinary PR2 continuity evidence.

For each migrated family, record the old entry points and writers, current consumers, legacy record count, replacement path, owner issue and removal gate. Once three consecutive ordinary attributed deliveries have used the new path and the required cross-variant evidence is present, audit production callers and retire that family's redundant writer/repair path. Historical decoding and evidence retention may remain without keeping a second writer.

Deletion is due in that family's cutover change or its explicitly linked immediately following cleanup change. If an old consumer remains, name it and keep the migration item open; do not mark the family complete while two authorities survive. Do not delete a recovery bridge needed by a currently unresolved incident.

Rollback before write cutover can switch the consumer back. After new operations are committed, route/finish those operations with the version that understands them; do not roll back to a writer that cannot interpret their receipts. Roll back new admission first, preserve in-flight ownership and reconcile external effects. Never implement rollback by rewriting history or guessing absence of an external effect.

**Exit:** All migrated operations have one production owner, obsolete recovery entry points have no callers, every old active row has a disposition, and the ordinary acceptance scorecard below passes. Archived specifications and evidence are retained.

## Ordinary acceptance scorecard

Keep the original program gates and add cost/ergonomics measures. Use existing durable records plus native Git/CI evidence; do not create a benchmark service. Tests and fault injection prove safety boundaries; ordinary runs prove production usefulness.

| Dimension | Required evidence |
| --- | --- |
| Correctness | Zero observed false success, lost work, conflicting ownership or duplicate external effects in required fault tests and live canaries; each claim names its tested scope. |
| End-to-end delivery | Three consecutive ordinary PR2 Candidates complete full provenance, authorized Verdict, required Delivery and Completion Check across at least two recorded variants. No synthetic work and no direct PR2 worker inspection. |
| Autonomy | Zero operator commands after initial admission in those ordinary runs; record every intervention and control-only model turn instead of hiding repair work. Genuine new authority decisions remain explicit and are reported separately. |
| Dispatch | Existing >=90% eligible automatic useful dispatch within two minutes, with exact numerator/denominator, sample sufficiency and exclusions. Insufficient ordinary samples keep acceptance open. |
| Continuity | Preserve <=2 minute eligibility-to-ACK, Candidate-to-review-start, correction-to-ACK and verified-prerequisites-to-settlement targets. Pause clocks only for recorded unresolved external prerequisites; internal bugs/queues are not free exclusions. |
| Latency | Assignment ACK → first committed output; Candidate → accepted Verdict; correction ACK → successor Candidate; settlement → next eligible ACK. Report p50/p90 only with sample counts and queue/execution separation; small samples cannot support causal claims. |
| Agent ergonomics | One default orientation; no manually copied derivable identities on the migrated ordinary path; linked drill-down; same operation after restart; compact context with disclosed omissions. Compare actual input/output tokens and calls with baseline. |
| Resource cost | Required final verification run once per matching SHA/input set; serial heavy checks and full-tree cleanup; measure repeated commands, peak RSS, retained bytes and model usage where available. Unknown usage is not zero. |
| Learning | Demonstrate applicable evidence/lesson reuse and stale-context invalidation; no automatic grant of policy authority. |
| Simplification | Enumerate removed writers, fallback predicates, public repair branches and redundant schemas/receipts. Line reduction alone cannot satisfy this gate. |

A safety violation blocks that family's cutover and triggers diagnosis. A cost regression without safety failure requires a documented tradeoff or rollback of the treatment; do not accept abstraction growth merely because the code is greener.

## Complete disposition of open Linear work

Snapshot: 28 open issues in Agent Orchestration on 2026-09-12. Titles are preserved verbatim. Rows are planning dispositions, not new statuses, assignments or a competing execution queue. Detailed issue-specific scope and acceptance text used for Linear publication is retained in the [alignment payload](2026-09-12-linear-plan-alignment.json); the v2 contract and this plan govern future architecture.

| Existing issue | Phase | Revised scope or preserved acceptance |
| --- | --- | --- |
| [INFRA-280](https://linear.app/jo-solutions/issue/INFRA-280) — Make Core the sole lifecycle authority | M1–M2 | One commitment owner and progressing review operation; no global lossless-facade prerequisite. |
| [INFRA-281](https://linear.app/jo-solutions/issue/INFRA-281) — Make Seats and Runs provider-neutral | M1, M4 | Stable Seat, temporary Run; sufficient Brief plus reusable context; two attributed variants. |
| [INFRA-282](https://linear.app/jo-solutions/issue/INFRA-282) — Introduce the Execution Environment boundary | M1 | Separate custody/process/session lifetimes; production owner capability proves the whole path. |
| [INFRA-283](https://linear.app/jo-solutions/issue/INFRA-283) — Unify effects and Connectors | M1–M2 | Shared effect primitive and one Verdict parse; keep native uncertainty and domain predicates. |
| [INFRA-284](https://linear.app/jo-solutions/issue/INFRA-284) — Build one read model and make the web Console primary | M3 | Reuse graph/context projection; consistent eligibility, freshness, compact deltas. |
| [INFRA-285](https://linear.app/jo-solutions/issue/INFRA-285) — Shadow, cut over, prove, and remove | M1–M5 | Vertical cutovers, ordinary canaries, consumer inventory, explicit deletion gates. |
| [INFRA-286](https://linear.app/jo-solutions/issue/INFRA-286) — Prove the parallel PR2 continuity lane with ordinary migration canaries | M0–M5 | Preserve PR2 isolation, four transition SLOs and ordinary fully attributed canaries. |
| [INFRA-290](https://linear.app/jo-solutions/issue/INFRA-290) — Re-audit the canonical Harness contract through fresh Reviewer generation 3 | M0 | Review v2 successor design through currently eligible authority; preserve INFRA-279 history. |
| [INFRA-288](https://linear.app/jo-solutions/issue/INFRA-288) — Prevent foreground assignment thrash across unsubmitted Builder leases | M1 | Singular foreground writer, pause guard and issue hold; immutable provenance stays immutable. |
| [INFRA-289](https://linear.app/jo-solutions/issue/INFRA-289) — Make archived role chats permanently ineligible and replace from Brief | M1 | Compose replacement; preserve retirement; distinguish observation uncertainty from retirement. |
| [INFRA-293](https://linear.app/jo-solutions/issue/INFRA-293) — Fail closed before admitting Candidates with partial provenance | M1 | Complete provenance before protected effects; append-only successor/correction, no backfill. |
| [INFRA-292](https://linear.app/jo-solutions/issue/INFRA-292) — Scope stale ReviewerFix receipts to their owning Candidate | M2 | Old uncertain publication blocks only its own Candidate/branch; retain equivalence proof. |
| [INFRA-277](https://linear.app/jo-solutions/issue/INFRA-277) — Resume an existing Delivery when its external prerequisite arrives | M2 | Prerequisite arrival resumes existing delivery exactly once at unchanged SHA. |
| [INFRA-246](https://linear.app/jo-solutions/issue/INFRA-246) — Let Reviewer Runs apply policy-safe mechanical corrections | M2 | Mechanical Reviewer fixes by ambiguity/authority; invalidate evidence for changed SHA. |
| [INFRA-275](https://linear.app/jo-solutions/issue/INFRA-275) — Bound ClaudeCodeLocal context input for an explicit Run | M1 | Explicit session bypasses stdin; bounded hook parsing and unchanged identity checks. |
| [INFRA-313](https://linear.app/jo-solutions/issue/INFRA-313) — Wake the persistent Orchestrator from project lifecycle transitions | M3 | Action-bearing Coordinator wakes and cursor catch-up; healthy ACK churn costs no model turn. |
| [INFRA-253](https://linear.app/jo-solutions/issue/INFRA-253) — Prove Core dispatches eligible Slices before a Builder waits | Evidence throughout | Keep live-ledger audit evidence-only; graph/refill/latency/guardrail evidence still required. |
| [INFRA-315](https://linear.app/jo-solutions/issue/INFRA-315) — Add impact-driven testing and reuse SHA-bound verification | M3 | Extend existing Verifier; impact selection, exact applicability, one full gate per final SHA. |
| [INFRA-296](https://linear.app/jo-solutions/issue/INFRA-296) — Govern descendant-tree RSS and serialize heavy Node verification | M0, M3 | Keep enforced tree RSS/pressure/serialization/cleanup and corrected packet/predecessor guards. |
| [INFRA-298](https://linear.app/jo-solutions/issue/INFRA-298) — Own and recover every managed worktree beneath the state root | M0, M3 | Keep owned state-root allocation and guarded reclamation across every checkout class. |
| [INFRA-273](https://linear.app/jo-solutions/issue/INFRA-273) — Garbage-collect inactive Environment artifacts with Receipts | M3 | Bounded runtime GC through shared retention policy; preserve dry-run keep set. |
| [INFRA-242](https://linear.app/jo-solutions/issue/INFRA-242) — Keep Environment and Run artifacts outside source Checkouts | M3 | Move runtime debris with verified references; preserve source, secrets and user work. |
| [INFRA-241](https://linear.app/jo-solutions/issue/INFRA-241) — Make ClaudeCodeLocal Environment materialization deterministic | M0 | Keep narrow npm no-audit/no-fund materialization fix; no build framework. |
| [INFRA-314](https://linear.app/jo-solutions/issue/INFRA-314) — Recover legacy delivered Reviewer wake without duplicate admission | M0 bridge | Keep exact legacy-row bridge; retire only after history inventory and replacement proof. |
| [INFRA-316](https://linear.app/jo-solutions/issue/INFRA-316) — Reconcile an already-admitted pending Reviewer wake without duplicate input | M0 bridge | Keep exact native-admission repair; no duplicate input or fabricated semantic Verdict. |
| [INFRA-317](https://linear.app/jo-solutions/issue/INFRA-317) — Reconcile a completed admitted Reviewer turn to stalled for exact retry | M0 bridge | Keep bounded incident bridge; verify actual continuation, not merely pending state. |
| [INFRA-318](https://linear.app/jo-solutions/issue/INFRA-318) — Prove owner-only Reviewer admission from Desktop transcript | M0 bridge, M1 | Reuse exact native owner proof for ordinary admission; preserve RPC path and all receipt-loss/no-duplicate guards. |
| [INFRA-319](https://linear.app/jo-solutions/issue/INFRA-319) — Decouple Fable seat identity from issue worktree custody | M0 bridge, M1 | Prove seat-owned workspace authority; preserve the existing session after custody transfer without arbitrary cwd fallback. |

No requirement is silently closed by the matrix. In particular, the known contradiction between INFRA-288's proposed immutable provenance recapture and INFRA-293's immutable-history guard is resolved in favor of preserving the original and using proven append-only correction/successor evidence. INFRA-289's already retired identities remain retired; incomplete visibility observations do not create new permanent retirements. INFRA-290 reviews the successor target, not a reassertion of superseded mandatory stages.

Existing Linear blocking relations and runtime admissions remain unchanged by this planning edit. At execution, inspect the actual predecessor evidence and existing guards. If a relation is stale, reconcile it through the normal planning/authority boundary rather than bypass it because the phase table looks ready.

## Changes to existing local plans

- [Neutral bindings](2026-09-06-neutral-bindings.md) now verifies and reuses the implemented binding services, concentrating on the exercised capability path rather than building a universal facade.
- [Role packages](2026-09-06-role-packages.md) now preserves existing snapshots and focuses on complete attribution, useful continuation context and bounded lesson reuse.
- [PR2 controls and validation](2026-09-06-pr2-controls-validation.md) now treats concurrency as a ceiling, uses one projection and event-driven work loop, and keeps ordinary evidence separate from synthetic tests.
- [Task 3 evidence](2026-09-06-pr2-controls-validation-evidence.md) remains the append-only destination for new ordinary observations; no acceptance was manufactured by this revision.
- The completed INFRA-302 correction checklist remains historical implementation evidence. Its checked items are not reset or recast as proof of this migration.

## Implementation discipline

Use the source owners and exact examples in the refactoring audit as starting points; revalidate against the then-current Commit before editing. Write behavioral regressions for changed safety/continuation semantics, not tautologies about fields or arbitrary line counts. Exercise real service composition with native I/O replaced at the edge, then prove ordinary live behavior. Run focused and required project checks once for the final inputs and reuse their evidence.

Each change description should state the user-visible improvement, the old path removed or scheduled for removal, the invariant retained, and the evidence. Add a new abstraction only when it eliminates duplicated production decisions or enables a required capability. This plan grants no reason to add another general planner, policy engine, message relay or lifecycle framework.

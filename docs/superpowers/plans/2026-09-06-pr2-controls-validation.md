# PR2 controls and live validation implementation plan

Updated: 2026-09-12. Governed by the [agent-centered contract](../specs/2026-09-12-agent-centered-harness-contract.md) and M0–M5 of the [migration plan](2026-09-12-agent-centered-harness-migration.md).

## Goal and authority

Keep ordinary PR2 delivery moving while proving that Harness becomes easier to use and less expensive to run. Preserve one active Work Item, at most one dependency-ready successor, bounded useful independent Slices, exclusive writers and enforced host resources.

Observe PR2 only through authorized durable Harness outcomes and external delivery evidence. Do not inspect, message, monitor, prompt or manipulate PR2 worker tasks, panes, sessions or processes. Existing Harness mechanisms and bound Seats own execution. The previous Task 3 instruction to inspect worker processes is superseded by this explicit boundary.

The six-Slice setting is the default ceiling and the target occupancy whenever that much useful independent work exists; idle Slices beside ready independent work are a fault. It is not an acceptance assertion, and work is never invented or split finer than its integration cost justifies to reach it. Agents choose decomposition only when it offers useful independent progress after integration and resource costs.

## Task 1: Completion-driven useful work

Relevant owners: INFRA-253's evidence-only audit, INFRA-280/284 for implementation consolidation, INFRA-313 for action-bearing coordination.

- [ ] Verify existing child-completion/dependency-release/return/before-wait behavior using durable evidence; do not reimplement already delivered refill logic.
- [ ] Reuse the graph's eligibility and conflict reasons in orientation and actual admission.
- [ ] Preserve deduplication, standing authorization, file/resource claims, pause and foreground ownership.
- [ ] Make relevant events durable and catch up by cursor; coalesce routine changes while the agent is working.
- [ ] Ensure unchanged healthy state is quiet and does not consume a Coordinator turn. Known continuation is handled by its owning operation.

Focused deterministic tests may exercise fixtures; they do not count as ordinary PR2 delivery evidence. INFRA-253 stays open if its actual live sample is insufficient.

## Task 2: Context, verification and resource cost

Relevant owners: INFRA-281/284/315/296/298/273.

- [ ] Provide compact orientation and drill-down with freshness, pending handles and actual useful choices.
- [ ] Reuse valid verification evidence before launching another command. Keep focused/impact-selected checks, the mandatory safety map and one full authoritative gate per final Candidate SHA.
- [ ] Enforce sequential heavy Node/TypeScript work at process launch, descendant accounting, configured host-pressure thresholds and full-tree cleanup.
- [ ] Preserve state-root allocation and guarded retention/reclamation. Never use a dirty or live worktree as cleanup headroom.
- [ ] Measure required test runs, redundant commands, input/output tokens where available, control-only model turns, peak RSS and retained bytes.

No extra scheduler, polling model, custom build system or new telemetry database is required.

## Task 3: Live evidence and disposition

Evidence destination: [PR2 controls Task 3 evidence](2026-09-06-pr2-controls-validation-evidence.md). The archived throughput plan (`docs/archive/plans/2026-09-06-pr2-throughput-experiments.md`) and its trial identities remain unchanged.

- [ ] Record exact ordinary sample counts and runtime/model/package/policy/Commit attribution.
- [ ] Retain >=90% automatic eligible useful dispatch within two minutes and the four continuity transition SLOs.
- [ ] Observe three consecutive ordinary Candidate → Verdict → Delivery → Completion Check runs across at least two recorded variants, with zero post-admission operator commands.
- [ ] Record critical-path times, queue/execution separation, exclusions, rework and guardrail violations. Unknown measurements remain unknown.
- [ ] Retain a variant only on repeated improvement without weakened outcomes or authority. Report small-sample/workload limitations rather than claiming causal proof.
- [ ] After the scoped migration gates pass, retire superseded production consumers under INFRA-285. Keep evidence readable and unresolved incident recovery available.

Task 3 remains incomplete until the ordinary evidence proves it. This revision does not add a passing trial, close a Linear issue, or authorize a runtime change.

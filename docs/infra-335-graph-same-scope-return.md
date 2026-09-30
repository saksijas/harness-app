# INFRA-335: return graph-discovered post-merge same-scope work through the owned Builder

`hermes-orchestrator work-graph return-scope` is the one supported,
audited transition for a defect that a roadmap verification node
discovers *after* the candidate that should have delivered it has
merged, when no CI failure packet captured the defect.

## The problem

The M3 fresh-production rehearsal node (`roadmap:pr2-m3-fresh-prod-rehearsal`)
found a same-scope OLD-3150 defect (`LegacyValidationLiftError` on the
production `boundsChecks`-without-`runtimeBindings` shape) with the
lane in this durable state:

- review `review:pr2:fable_ready-old-3150-18129bcaa6c2-20260914T162034`
  is `merged` (reviewed `18129bca…`, merge `b680e2e4…`);
- worktree lease `f04d3b0f…` is still written by Sol
  (`writer_role='sol'`, `writer_ref='<thread>:1'`, `writer_generation=38`,
  `submitted_candidate_sha=18129bca…`);
- the CI repair wake for that merge is already terminal, so
  `ci-repair-escalate` refuses ("no pending or delivered CI repair wake");
- `queue-add` cannot readmit an already-admitted issue.

Every existing return path either needs a CI failure packet or a fresh
issue. Nothing could move the merged scope back to the Builder without a
raw `state.db` edit, which is forbidden.

## INFRA-343: the return left no active implementer, and linked a
## verification node to the issue's own execution identity

The live OLD-3150 recovery (recorded in
`~/.local/share/hermes-orchestrator/recovery-notes/pr2-m3-intake-link-repair-20260915T044840Z/README.md`)
found this transition, as landed for INFRA-335, was incomplete on both
ends of the graph:

- **No active implementer.** The queue transition, correction delivery,
  and lease transfer alone left the issue `in_development` with both
  prior `lead_assignments` rows `superseded` and the `work_claims` row
  `closed` — no active Builder assignment ever resolved. `candidate
  submit` then captured immutable *partial* provenance (no implementer
  seat/generation/package resolved), and `target-issue` refused the
  already-admitted issue (`_ADMITTED_STATES` allows only
  queued/blocked).
- **A verification node linked to the issue's execution identity.** The
  return set `work_nodes.issue_id` to the issue. Once that
  verification-only node reached a terminal state (`done`),
  `project_work_graph.issue_execution_active` read the terminal,
  UNBOUND node linked to the issue as terminating the issue's *own*
  execution — even though the issue itself was still genuinely in
  development — and `candidate submit` refused `node_terminal`.

Two changes close this, plus a supported repair for an issue already
left in exactly this orphaned shape:

### A. The return composes the Builder's fresh assignment and claim, in the same transaction

After the review CAS, correction delivery, queue transition, and writer
lease transfer above, `return_same_scope_in` composes — on the SAME
connection — the project's live development cell's fresh,
package-bearing `LeadAssignment` and its active development
`WorkClaim`, exactly as `issue_targeting.compose_issue_target` composes
a fresh target:

1. resolve the project's one live (`state='active'`, `lane_role=
   'development'`) development cell and its current session from
   `project_cells`, re-verified with
   `issue_targeting._prove_live_development_cell`;
2. resolve the seat's immutable package with
   `package_binding.bound_package_in` (`worker_bindings` joined to
   `seat_package_bindings`) — refuse (zero writes) on no package, or on
   a binding naming a different session (a stale binding);
3. `WorkClaims.open_in(..., role="development")` (idempotent);
4. supersede any live package-less/foreign-package epoch for this
   exact `(issue, session)` exactly as `compose_issue_target` does
   (`supersede_published_in` for a `published` epoch;
   `LeadAssignments.publish_in` supersedes an `acknowledged` one
   itself), then publish a FRESH epoch —
   `instruction_id="graph-same-scope:<correction_id>"`,
   `queue_transition="in_development->in_development"`,
   `package_hash`/`seat_generation` from the managed binding,
   `worktree_lease_id=<the same lease>`, `work_claim_id=<the opened
   claim>`, `instruction_body` = the correction's required fix plus its
   required tests (bounded), `instruction_provenance="graph_same_scope"`.
   A superseded assignment is never revived.

Worker identity (cell, session, package, seat generation) is derived
ONLY from the managed `project_cells`/`worker_bindings`/
`seat_package_bindings` state — never from a caller argument.
`return_same_scope_in` accepts optional keyword-only collaborators,
`assignments: LeadAssignments` and `claims: WorkClaims`; when a caller
passes neither (the CLI's merge-flow composition), it composes them from
the review service's own database and event store, so the real
`work-graph return-scope` path publishes the assignment and opens the
claim with no extra wiring.

### B. The node never gets `issue_id` set

Step 6 above no longer sets `work_nodes.issue_id`. The node is still
CASed to `state='blocked'`, `parked_reason='same-scope correction <id>
on <issue>'`, on its read state/`updated_at`, with the same
`work_graph.node_state` event — it is simply never linked to the issue.
Verification evidence nodes and execution bindings are now kept
distinct, so a terminal, unbound node can never again be misread as
terminating an issue's own execution.

### C. A supported, idempotent repair for an issue already in the orphaned shape

An issue already left in exactly the live OLD-3150 shape (returned
before this fix landed: `in_development`, a durable
`review.scope_returned` event, no live assignment, no active claim, a
`fable`-owned lease) is repaired through the EXISTING `target-issue` /
`issue_targeting.compose_issue_target` — no new CLI flag.
`issue_targeting._same_scope_return_needs_repair(connection,
project_key, issue_id)` admits an `in_development` issue into the
ordinary admitted-state gate ONLY when, on the same connection:

1. a `review.scope_returned` event exists for this issue;
2. no live (non-`superseded`) `lead_assignments` row exists for the
   issue;
3. no active `development` `work_claims` row exists for the issue;
4. the issue's one live worktree lease has `writer_role='fable'`.

When it admits, `compose_issue_target` journals
`issue_targeting.same_scope_repair` and otherwise runs completely
unchanged: the package comes from the managed binding, the EXISTING
lease is adopted (never a new worktree), the claim is opened, and one
package-bearing assignment is published bound to that lease — one
transaction. A second call is a zero-write replay of the same composed
target (idempotent). An issue `in_development` for any other reason (a
live assignment, an active claim, a `sol`-owned lease, or simply no
recorded return) is refused exactly as before — this is never a
general door to retargeting arbitrary in-development work.

### D. Retry/crash

Both paths above run inside one transaction: a failure anywhere rolls
back everything (review, queue, correction, lease, assignment, claim),
and neither duplicates an assignment, claim, correction, or worktree on
retry — the fresh-return path replays through its existing
`idempotency_key`, and the repair path replays through
`compose_issue_target`'s existing zero-write idempotency.

## The transition

`graph_same_scope.return_same_scope_in` runs on the caller's open
`BEGIN IMMEDIATE` transaction and composes exactly the primitives
`ReviewService.escalate_ci_failure_in` already proves, in the same order:

1. review CAS `merged -> qa_rejected` (reason `graph_same_scope: …`,
   projection `after_rejection`), plus `review.scope_returned` and the
   packet-bearing `review.qa_rejected` events;
2. `queue.transition_if_in(... IN_DEVELOPMENT ...)` from any of
   queued / in_development / review / qa / post-merge acceptance / done;
3. the Linear projection intent journaled under the existing
   `linear:<issue>:qa-rejected:<review_id>` effect id, applied
   post-commit by `complete_ci_escalation` and otherwise replayed by
   `reconcile_returned_projections`;
4. one `Important` correction packet delivered through
   `lead.deliver_in(source="graph_same_scope")` — evidence is the
   content-hashed evidence file, the acceptance criterion is `--reason`,
   the required correction is `--correction`, and `--required-test`
   (repeatable) names the regressions;
5. `WorktreeLeases.transfer_writer_in(sol -> fable)` on the exact lease,
   with the physically observed HEAD and cleanliness, clearing the
   submitted candidate so the lane can accept new work;
6. the node parked (`state='blocked'`, `parked_reason='same-scope
   correction <id> …'` — **never** `issue_id`, see INFRA-343 below)
   through a CAS on the node's read state and `updated_at`, plus a
   `work_graph.node_state` event;
7. the Builder's fresh, package-bearing assignment and active
   development claim, composed on this same connection (INFRA-343 part
   A below);
8. a `work_graph.scope_returned` event keyed by `--idempotency-key`
   carrying the whole request fingerprint and result, including the
   fresh `assignment_id`, `claim_id`, `cell_id`, `session_id`, and
   `package_hash`.

Every predicate is re-read inside that transaction, and any refusal
raises `SameScopeRefused` before the first write or unwinds the whole
transaction: a refused command changes nothing.

### Predicates (all fail closed)

- **Authority.** `--thread`/`--generation` must name the *current ready*
  `reviewer_channels` row of the project (the calling Sol), and that
  `thread:generation` must be the lease's exact writer. There is
  deliberately no operator mode: coordinator note 3e7d0095 on INFRA-335
  found that an optional decision-backed path accepting a pending,
  rejected or unrelated decision widens authority, and the smallest
  acceptable surface is the exact Sol-owner path only. An `approved`
  `operator_decisions` row for the same issue authorizes nothing here.
  Never an environment variable.
- **Exact identity.** `--review-id` must be the newest review of the
  issue, `merged`, with a merge sha; `--lease-id` must be the issue's one
  live lease, written by `sol` as the calling Sol's `thread:generation`,
  at exactly `--writer-generation`, recording
  the reviewed candidate as its submitted sha; `--node-id` must be an
  authorized, non-optional, nonterminal roadmap node of the project that
  is unbound or already bound to this issue.
- **Physical proof.** The leased worktree is observed with real git
  (`verified_head_sha`, `status_of`), never asserted; it must be clean and
  at the reviewed candidate. The transfer primitive re-checks both.
- **Gates.** `execution_allowed` (system OFF/wind-down), `project_pauses`,
  and an already-pending `lead_corrections` row on the issue each refuse.
- **Evidence.** `--evidence-sha256` must equal the SHA-256 of
  `--evidence-file`'s bytes.
- **Idempotency.** A replay with the same key and the same request
  fingerprint returns the prior durable result with `replayed: true` and
  zero writes (the outbox is not re-notified and the projection is a
  no-op). The same key with a different fingerprint is refused. A second
  return of the same review under a different key refuses on the review
  CAS: one return, ever, per merged review.

### What it never touches

No CI repair wake is created, claimed, escalated or settled; the
`ci_merge_ledger` is untouched; no CI outcome is asserted; the merged
commit and the integration branch are untouched; `state.db` is written
only through the transaction above.

## OLD-3150 recovery example (historical, inapplicable, non-runnable)

**Current boundary (INFRA-344).** OLD-3150 is completed. After INFRA-343
merged and activated (generation 60, `ce922d3386811827d68a528e0f87f95ee8766c87`),
OLD-3150 was completed externally through the user-authorized
integration of PR Jo-Solutions-Engineering/jo-loans#3599 into
`polysizer-refactor-2` at `b22e49c2652586aef7c9ca1d56e7b1815632b2fe`, and
the supported queue completion is done (`admitted_issues.OLD-3150.state`
is `done`; its `issue.completed` event is durable). Both OLD-3150 lead
assignments are superseded and its development claim is closed. The PR2
Helper retains C1 / 1ALL-3285. **Nothing below is a live procedure:**
OLD-3150 must not be restored, retargeted, reopened, or given a
successor, and no competing writer may be created for it. The
`target-issue` example below is retained only as historical evidence of
the defect INFRA-343 fixed; it is inapplicable to the current state and
must not be run. Evidence:
`~/.local/share/hermes-orchestrator/recovery-notes/INFRA-343-postmerge-old3150-terminal.md`.

**Future same-scope repairs use current state and ownership.** A fresh
repair for any other issue must be composed from that issue's own current
durable state (its live lease, its live development cell and session, its
managed worker binding and package) through the supported paths in
sections A and C above, never from the OLD-3150 identifiers recorded
here. The permanent runtime fix (the return composes the assignment and
claim atomically; `target-issue` repairs an already-returned orphan) stays
active and needs no per-issue instructions.

### Regression context: the orphaned return this fix corrected

The live OLD-3150 same-scope return ran on runtime 571eb17, before
INFRA-343, and is durable: `work_graph.scope_returned` under idempotency
key `pr2-m3-fresh-prod-rehearsal:old-3150:18129bca` exists and its stored
result carries no `assignment_id`/`claim_id`. That is the exact orphaned
shape section C recognizes and the regression suites reproduce:
`in_development`, a durable `review.scope_returned` event, no live
assignment, no active claim, and the one live worktree lease
(`f04d3b0f30cf4cb99c18130ac6822a6a`, writer `fable`). Rerunning
`work-graph return-scope` with that key was never a repair: the
idempotent-replay branch returns the stored payload verbatim with zero
writes before any predicate runs. The command that produced the event is
kept as a record of what happened, nothing more:

```
hermes-orchestrator work-graph return-scope \
  --project pr2 --issue OLD-3150 \
  --node-id roadmap:pr2-m3-fresh-prod-rehearsal \
  --review-id review:pr2:fable_ready-old-3150-18129bcaa6c2-20260914T162034 \
  --lease-id f04d3b0f30cf4cb99c18130ac6822a6a --writer-generation 38 \
  --thread 01a08ce9-a812-7d01-b9e4-86ab81af1e3d --generation 1 \
  --evidence-file ~/.local/share/jo-database-snapshots/pr2-evidence/m3-fresh-prod-rehearsal-58ee5ac4/README.md \
  --evidence-sha256 "$(shasum -a 256 ~/.local/share/jo-database-snapshots/pr2-evidence/m3-fresh-prod-rehearsal-58ee5ac4/README.md | cut -d' ' -f1)" \
  --reason "M3 fresh-production rehearsal on 58ee5ac4 fails phase bind-sizer-eligibility-rule-refs: the direct-path validation lifter refuses production SizerVersions whose legacy boundsChecks carry no runtimeBindings" \
  --correction "In validation-legacy.ts lift a legacy bounds check whose valueSource has no binding path to its retired never-runs behaviour (drop the entry, and drop unbound names from a fallback gate's allUnset) instead of throwing; keep strict refusal for genuinely malformed blocks" \
  --required-test "frozen regression on the exact production shape (boundsChecks + inputChecks, no runtimeBindings): lift succeeds, engine emits no bounds issue, idempotent, raw bytes/hash untouched" \
  --required-test "rehearse-preview-hydrate.sh run 1 and run 2 (idempotency) both exit 0 with the receipt checksum unchanged" \
  --idempotency-key pr2-m3-fresh-prod-rehearsal:old-3150:18129bca \
  --json
```

### Historical `target-issue` example (do not run)

While OLD-3150 was still in the orphaned shape, the supported repair was
the existing `target-issue` / `compose_issue_target` composition against
the then-preserved PR2 development cell and session, adopting the
existing `feature/old-3150` lease and its checkout
`/Users/josystem/Work/jo-loans-issue-OLD-3150` without provisioning a
successor worktree, gated on a coordinated handback that never became
necessary. It is recorded here only so the fix's intended shape stays
verifiable against the regression suites; the issue is now completed, its
lease and assignments are terminal, and the command is inapplicable and
non-runnable against current state:

```
# HISTORICAL — OLD-3150 is completed; do not run.
hermes-orchestrator target-issue OLD-3150 \
  --project pr2 \
  --cell 68da578c-605a-4d73-a383-632cbe954e00 \
  --session f1a4df62-2659-4d51-ab5c-c9090711ca2e \
  --instruction <durable instruction id supplied by the coordinator> \
  --json
```

The postconditions the regression suites still prove for a genuine
orphaned return are: one published, package-bearing `lead_assignments`
row bound to the issue's live lease; one active `development`
`work_claims` row; the issue `in_development`; the lease writer `fable`;
one `issue_targeting.same_scope_repair` event; and a second identical
call replaying the same assignment and claim with zero writes. Historical
partial provenance (the OLD-3150 `d5a06022` capture) is never rewritten
by any repair.

## Out of scope

The broader graph candidate PR #257 (`897fa6e`) stays a draft and is not
a dependency of this transition.

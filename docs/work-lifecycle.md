# Work lifecycle

INFRA-548. The path one issue takes from admission to Done, each stage
with its table/event, the refusal codes that can stall it (from
`src/hermes_orchestrator/refusals.py`), and the command that clears each
one. Refusal text below is quoted (lightly trimmed) from that module;
`{issue}`/`{project}`/... placeholders are filled from the refusal's own
context. See `docs/reference/state.md` and `docs/reference/events.md`
for the generated, authoritative table/event inventory this draws on.

## 1. Admission

An `AdmissionRequest` is admitted into the private queue
(`queue.py`), writing `admitted_issues` (creating migration
`0001_initial.sql`) and emitting `issue.admitted`. Admission is ranked
and re-ranked (`issue.reprioritized`, `issue.reactivated`) but not yet
dispatched to any worker.

Refusals:
- `admission_parked` -- "the issue's admission is blocked or paused (a
  Coordinator or operator parked it)". Clears with
  `hermes-command --json '{"intent": "retry", "issue_id": "{issue}"}'`
  (operator action: `retry`).
- `project_paused` -- "the project is paused, so its queued issues are
  not dispatched; a pause is an operator decision". Clears with
  `hermes-command --json '{"intent": "resume", "project_key":
  "{project}"}'` (operator action: `resume`).
- `not_in_work_graph` (a queued admission the work graph has not yet
  derived a node for -- a narrow race between `explain`'s graph snapshot
  and its admissions read) / `unknown_admission_state` (the row holds a
  state `explain` does not recognize, written outside `QueueService`) --
  both clear by re-reading: `explain issue {issue}`.

## 2. Target

An admitted issue is targeted at one eligible cell/session
(`compose_issue_target`, `issue_targeting.py`), emitting `issue.targeted`
/ `issue_targeting.instruction` and (via `cells.py`) `issue.started`.
This is the transition into `in_development`, gated on dependency
readiness, occupancy and any pending operator decision, and consumes the
exact target session's intake ACK before advancing.

Refusal:
- `operator_decision_pending` -- "a pending operator decision (INFRA-563:
  for example a graph_blocked Coordinator escalation) holds the issue
  open; only the operator's answer through apply_operator_decision
  clears it". Clears with `hermes-command --json '{"intent":
  "apply_operator_decision", "decision_id": "{decision_id}", "status":
  "<approved|rejected>", "answer": "<answer>", "source_message":
  "<message>"}'` (operator action: `answer`).

## 3. Claim

Once a worker is actually working the issue, a `WorkClaims` row opens
(`work_claims.py`, table `work_claims`, creating migration
`0062_work_claims_worker_bindings.sql`) -- separate from packet delivery
state, so it survives any number of superseded/re-published assignment
packets and closes only on an explicit ownership event, never as a side
effect of packet lifecycle. `worker_bindings` (same migration) tracks the
concrete worker as a monotonic generation sequence, so rotating it never
disturbs the claim.

Refusals:
- `development_without_claim` -- "the admission says in_development but
  nothing works the issue: no work claim and no unresolved correction".
  Clears with `issue-requeue --project {project} --issue {issue}` (a
  no-op write if any work is actually live).
- `binding_renewal_required` -- "a roadmap alias bound to the issue is
  parked on 'scope changed; explicit binding renewal required' and the
  automatic renewal refused (a real scope change, widened claims or a
  changed completion policy); an explicit work-graph bind at the
  binding's current revision, after checking the new scope, renews it
  (INFRA-563 correction e8be1591 packet 3)". Clears with `work-graph
  bind --node-id {node} --execution-node issue:{issue} --completion
  {completion} --expected-revision {revision}` (operator action: `bind`;
  decider: Coordinator).

## 4. Children / subagent packets

A lead may delegate bounded units of work to subagents:
`subagent_packets.py` writes `subagent_packets` (creating migration
`0045_subagent_packets.sql`); reservation is an exactly-once
compare-and-swap keyed on the PreToolUse `tool_use_id`, and settlement
must match that same id. `lead_children.py` separately tracks
identity-exact child start/completion (`lead_children`,
`lead_child_invocations`, `lead_continuations`, `lead_restart_claims`)
so a lead turn that ends while children are still running resumes
automatically instead of needing an operator prompt (INFRA-195/215): an
intermediate completion queues `children.refill`, the completion that
empties the outstanding set queues `children.completed`, both
deduplicated and delivered through the channel hub.

Refusals: none -- this stage has no registered refusal code.

## 5. Submit

A candidate is pushed and its pull request opened; `candidate submit
{issue}` requires exactly one open PR for the lease branch at intake.

Refusals:
- `correction_binding_required` -- "the lease branch has an unresolved
  correction, so a submission must name the correction it implements".
  Clears with `candidate submit {issue} --correction <correction_id>`.
- `review_without_wake` -- "the admission says review but no open
  candidate wake or live verdict exists". Clears by pushing a new
  commit to the lease branch (the same sha cannot re-arm; an empty
  commit is fine), then `candidate submit {issue}`.
- `seat_runtime_thread_unavailable` -- "the channel's thread is a seat
  runtime cell, not a Codex task (usually a stale config/roles.yaml)".
  Clears with `--repo-root <daemon_checkout> candidate submit {issue}`.

## 6. Review

`reviews.py` records a verdict (`review.recorded`), which either returns
structured correction packets (`review.corrections`,
`review.rework_reopened`) or becomes `review.approved`. Table `reviews`
(creating migration `0008_qa_routing_reviews.sql`), written by
`reviews.py`, `merge.py` and `graph_same_scope.py`. Every state
transition is `review.<state>` -- see `docs/reference/events.md` for the
full enumerated set.

Refusal:
- `review_blocked` -- "the review is blocked: a merge-refused park, a
  merge-precondition block (draft, head moved, not mergeable, base or
  branch mismatch) or an implementer-provenance block". Clears with
  `merge-settle --project {project} --review {review}` -- the Merger's
  own decision, run only after the blocking cause is fixed.

## 7. PR / merge

An approved review merges only through `IntegrationMerge`
(`merge.py`), journaled in the CircleCI merge window with no CI query at
merge time (`ci_window.py`). `candidate_pull_requests` (creating
migration `0121_candidate_pull_requests_custody.sql`, written by
`github.py`) tracks PR custody. `settlement.py` binds the strict verdict
to every identity (project, issue, repo, branch, PR, base, candidate
sha, wake event, reviewer thread+generation, manifest version) in the
SAME transaction as the approved review, before anything crosses the
GitHub boundary (`settlement.recorded`); the merge claim itself is an
owner-token lease compare-and-set, so a crash at any journal boundary
leaves one resumable row.

Refusal:
- `settlement_failed_after_merge` -- "a merge was attempted and its
  settlement failed; the merge outcome must be reconciled before
  anything else moves". Clears with `merge-reconcile --project
  {project} --issue {issue} --event {event} --pr {pr} --resolve`.

## 8. CI ledger

`ci_merge_ledger` and `ci_reconciliation_claims` (creating migration
`0007_ci_merge_ledger.sql`, written by `ci_window.py`) record the merge
window's own view of CI outcomes; `ci_settlement.py` is the daemon's
periodic, bounded, idempotent tick (step 23 in `docs/architecture.md`'s
daemon-tick list): reconcile unresolved merged items against CircleCI at
most once per item, settle every review whose ledger now shows a
resolved outcome, register a CI-repair wake to the Reviewer's own thread
for a failed item with none yet, and attempt delivery of every
still-pending repair wake. `docs/reference/events.md` lists the full
`ci_repair.*`/`ci_window.*`/`ci_failure_groups.*` event families this
emits.

Refusals (issue-requeue's live-conflict family, `refusals.py`):
`requeue_ci_repair_wake` (a CI-repair wake still pending on the lease
branch), `requeue_ci_repair_custody` (a CI-repair custody still
accepting or finalizing) and `requeue_review_open` (a non-terminal
review still open) -- each retries once its holder clears; inspect with
`explain issue {issue}`.

`ci-repair-escalate`'s own finding-append refusals (INFRA-550):
- `correction_changed` -- "the open correction was acknowledged,
  appended to or resolved between the escalation's read and its write;
  nothing was written". Retry after re-reading the correction: run
  `ci-repair-escalate --project {project} --merge-sha <merge> --reason
  <finding>`.
- `correction_reserved_by_candidate` -- "a replacement candidate already
  holds the correction's reservation, so appending would move the
  correction under a candidate built against the old payload; nothing
  was written". Retry after that candidate's review settles; raise the
  finding on its review, or escalate the merge it produces with
  `ci-repair-escalate --project {project} --merge-sha <merge> --reason
  <finding>`.
- `correction_closed` -- "the merge's correction is resolved or
  superseded, so nothing appends to it; the refusal detail names the
  successor merge or the replacement candidate still in review". Retry
  after reading the named successor: a failing successor merge takes
  `ci-repair-escalate --project {project} --merge-sha <successor>
  --reason <finding>`.

## 9. Settle / completion

The `review.ci_settled` event (with the `review.settled` channel
receipt) / `settlement.reopen_skipped` and the completion
barrier (`completion_barrier.py`, referenced by `residual_dispositions.py`)
gate reaching Done on every blocking completion residual being
dispositioned.

Refusals (all cleared by `completion-dispose {issue} --project {project}
--disposition <same_scope|new_scope|obsolete> --decided-by <name>`,
plus the extra flag named): `undispositioned_residuals` (the issue
merged but has blocking completion residuals no disposition covers -- no
extra flag), `decider_required` (needs `--decided-by <name>`),
`evidence_required` (an obsolete disposition needs `--evidence
<key=value>`), `follow_up_required` (a new_scope disposition needs
`--follow-up-issue/--follow-up-title/--follow-up-priority
--follow-up-node`).

## 10. Activation

Independent of any one issue: `activation.py` proves a checkout (full
git HEAD sha, clean `src`/`pyproject.toml`/`uv.lock` tree, migration
maximum equal to the live database schema) before it supersedes the
prior active `runtime_activations` row (creating migration
`0042_runtime_activations.sql`) in one transaction. A failed validation
is recorded as a durable `failed` attempt (`runtime_activation.failed`)
while the prior activation stays active -- the daemon keeps running the
identity that last proved out. `post_merge.py` emits the
`activation.*`/`merge.advanced` family that drives an activation forward
after a merge.

Refusals:
- `live_runtime_identity_unavailable` -- "runtimes/ACTIVE is missing or
  unreadable, so no code may open the live database as its active
  runtime". Clears with `runtime-activate`.
- `live_schema_ahead` / `live_schema_differs` -- a runtime activation is
  transiently mid-flight (migrated but not yet flipped ACTIVE, or the
  live schema momentarily differs from the active runtime's migrations).
  Retries as the in-progress activation flips ACTIVE (a few seconds);
  only if it persists: `runtime-activate --apply`.
- `candidate_code_live_state` (code outside the active runtime -- a
  worktree or candidate -- may not open deployed state) /
  `stale_runtime_copy` (this code bundles fewer migrations than the
  database records) -- both retry through the installed ACTIVE launcher
  `<state_dir>/bin/hermes-orchestrator`, or a disposable `--state-dir`.

## Requeue (cross-cutting)

`issue-requeue` returns an `in_development` issue to `queued` and
refuses (writing nothing) if any work is still live. Beyond the codes
already listed by stage, the same registry enumerates
`requeue_live_claim`, `requeue_live_lease`, `requeue_process_active`,
`requeue_live_assignment`, `requeue_candidate_wake_pending` and
`requeue_issue_state_changed` (retry once the holder clears; inspect
with `explain issue {issue}`); `requeue_live_packet` and
`requeue_live_child` (retry after the packet is accepted, rejected or
failed, or the child completes); `requeue_work_node_active`
(`work-graph show --project {project}`);
`requeue_issue_not_in_development` (`explain issue {issue}`);
`requeue_unresolved_correction` (`candidate submit {issue} --correction
<correction_id>`).

## Release (cross-cutting)

`issue-release --project {project} --issue {issue} --reason <why>`
(INFRA-594) releases an IDLE claimed/assigned issue: in one transaction
it supersedes its published or acknowledged assignment, closes its work
claim, requests cleanup of its worktree lease and returns an
`in_development` issue to `queued`, journaling one `issue.released`
receipt. The command does not free the lease itself: the issue dispatches
again only after the worktree custodian's next reclaim tick
(`reclaim_requested`) reclaims the lease, because a still-live lease
parks it "already leased". It is the clear for an idle
`requeue_live_claim` / `requeue_live_assignment`. A retry of an already
released, queued issue writes nothing and answers with the same receipt.

Before requesting cleanup it proves, under the same write lock, that each
leased checkout is unworked: a clean tree and a HEAD already contained in
the remote integration branch or the remote lane branch (the
`checkout_unworked` probe in `worktrees.py`, which INFRA-593's target
expiry uses).
A Builder working directly in the lease leaves no row behind, so this git
probe, not the rows, is what keeps its work from being handed to the
custodian for removal.

Out of scope: a lease held by an open review (the INFRA-379 case) is not
idle and refuses `issue_release_live_work` with its existing clear (retry
once the review reaches terminal); releasing it would strand the review,
and clearing that deadlock needs a review-side terminalization.

Refusals (nothing written): `issue_release_live_execution` (a started
child, a nonterminal packet or an active process in the checkout; retry
once it completes); `issue_release_live_work` (an open review, candidate
wake, unresolved correction, active work node or CI repair; retry once
the holder settles); `issue_release_checkout_worked` (the leased
checkout is dirty or its HEAD is not on the remote, or git could not prove
either; commit and push the work then retry, or `target-issue` to reattach
the lane); `issue_release_not_releasable` (the issue is not queued or
in_development, `blocked` included; `explain issue {issue}`);
`settle_unknown_issue` (the issue is not admitted to that project);
`issue_release_state_changed` (a holder changed inside the
compare-and-set; re-run after `explain issue {issue}`).

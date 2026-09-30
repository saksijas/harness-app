# INFRA-446 — a cancelled CI workflow is not a failed merge

A CircleCI workflow whose terminal status is CANCELLED is no longer recorded
as a failed merge, and a merge already recorded that way is resolved by the
`ci-settle` command that already drives the CI ledger — no new subcommand, no
hand repair.

## The search (what exists, and what was extended)

Ran first, as the issue asks:

```
git grep -n -i "canceled\|cancelled\|conclusion\|ci_merge_ledger\|ci_escalated\|max_unresolved_ci_merges" src/hermes_orchestrator/
```

What it found, and what each thing turned out to be:

| Found | What it is | Used how |
| --- | --- | --- |
| `circleci.py:31-53` — `WORKFLOW_SUCCESS` / `WORKFLOW_FAILURE` / `WORKFLOW_NONTERMINAL`, `_JOB_FAILURE`, `_HELD_FAILURE_STATUSES` | **The** existing classification of CI conclusions | Extended in place |
| `circleci.py` `check()` — `manual_hold_success` | The existing NON-BLOCKING state for a non-success workflow (an approval-held workflow with no failed job classifies as success) | Reused: the cancelled rule is its twin and shares its three decision points |
| `github.py:2602-2610` — `_CHECK_RUN_FAILURE_CONCLUSIONS` / `_SUCCESS_` / `_NONTERMINAL_` | The GitHub Actions authority's parallel conclusion vocabulary | Deliberately unchanged — see "GitHub Actions" below |
| `ci_window.py` `_transition` / `_failure_packet` | The ledger writer: the single place a `failed` row and its correction packet are written | Read; the re-classification is its inverse and reuses the same evidence |
| `ci_window.py` `_supersede_failure_with_newer_head` | An existing pass at the TOP of `reconcile_at_intake` that clears a `failed` row a newer green head superseded | The shape the new re-classification pass copies |
| `ci_settlement.py` `CiSettlementTick.tick_project` | The existing periodic repair pass (`ci-settle`): reconcile, settle, retire non-actionable wakes, register/deliver repairs | Extended with one step before the reconciliation — no new command |
| `reviews.py` `escalate_ci_failure_in` | What turns a `failed` row into a Builder `ci_failure` correction (review `merged`→`qa_rejected`, issue →`in_development`, lease →fable) | The operation being undone |
| `lead_outbox.py` `resolve_correction_by_recovery_in` | The EXISTING correction-retirement path for a resolution with no replacement candidate (INFRA-375) | Reused verbatim for the correction |
| `reviews.py` `restore_escalated_ci_repair_founder_in` | INFRA-375's escalated-origin recovery | Its identity proofs and writes are mirrored; its lease fence is not (see "What is deliberately not reused") |
| `cli.py` `merge-reconcile`, `merge-settle`, `ci-repair-merged`, `ci-repair-begin/abandon/escalate`, `work-graph reconcile` | The candidate commands for the resolution | None fit: every one of them binds a CORRECTIVE merge or escalates. `ci-settle` already owns "drive this project's CI ledger forward" |

Live distribution, read-only, before any fixture was designed:

```
sqlite3 -readonly .../state.db "select state, substr(reason,1,80), count(*) from ci_merge_ledger group by 1,2"
```

* `resolved / ci_not_configured` ×92, `corrected / superseded by newer integration head <sha>` ×40 — the ordinary tail.
* The false failures, all in `pr2-reboot`, all with the identical reason
  `workflow Preview Deployment (Platform) canceled`:
  `dac8061bf70f` (PR #3698, 21:09Z), `16338c7095ee` (PR #3703),
  `587ae98ec03f` (PR #3714, 04:01Z) and `e0904c915c8b` (PR #3716, 05:07Z) —
  **four in nine hours**, i.e. this is recurring, not a one-off.
* `ci_repair_wakes.packet_json` carries the exact job evidence, which is what
  the fixtures are built from:
  * `587ae98e`: `Approve Reset Preview DB (294175) canceled` (an approval
    gate) + `Update Platform Preview Deployment (294181) canceled` —
    **cancelled-only**;
  * `a7f91c6c` (PR #3713), same cancelled workflow, but
    `Update Platform Preview Deployment (293648) **failed**` —
    **cancelled-plus-failed**, a genuine failure that must stay failed.
* `pr2-reboot`'s single resolved row reads `all workflows succeeded`, the
  reason the window writes only when exactly ONE authority is configured:
  CircleCI is this project's only CI authority, so the GitHub Actions
  classifier is not in play for this incident.

The loop the evidence shows, in full: `dac8061b` recorded a false failure →
correction `bc56078d` → the Builder **acknowledged it at 22:01 and delivered a
replacement candidate `e7a0efef` at 22:03** (rework of a merged, green tree) →
that replacement merged as `587ae98e` → **the same false failure again**,
correction `01b03342`. False failures do not just cost a window slot; they
manufacture the next merge that will produce the next false failure.

## Why the row was recorded failed

`circleci.py`'s `check()` fetches the jobs of every `on_hold`/`canceled`
workflow and, before anything else, looks for an actionable (non-approval) job
whose status is in `_HELD_FAILURE_STATUSES`. INFRA-333 P3 had made that set
identical to `_JOB_FAILURE`, which contains `"canceled"`. So
`Update Platform Preview Deployment … canceled` was read as "a job that
already ran and failed", the workflow became `held_failing`, and the pipeline
classified as a failure — even though the manual-hold rule right below it
would have classified the very same pipeline as a non-failure if that job had
been `blocked` instead of `canceled`.

## The change

### 1. Classification (`circleci.py`) — prevention

* `_JOB_CANCELLED = {"canceled"}` names the one status that means *stopped*,
  not *decided*.
* `_HELD_FAILURE_STATUSES = _JOB_FAILURE - _JOB_CANCELLED`. The other five
  (`failed`, `error`, `unauthorized`, `infrastructure_fail`, `timedout`) are
  unchanged: each names a job that ran to a non-passing verdict.
* `_HOLD_SUCCESS_JOB_STATUSES = {"success", "blocked", "not_run", "canceled"}`
  — this is what keeps INFRA-333 P3's fall-through closed. P3 added
  `"canceled"` to the failure set because an on_hold workflow with a held
  approval plus a cancelled job was neither `held_failing` nor
  `manual_hold_success` and therefore never resolved. It is closed here from
  the other side instead: such a workflow is now a manual hold success.
* A new `cancelled_no_failure` set: a workflow whose status is `canceled` and
  whose COMPLETE job snapshot contains **at least one** actionable job and no
  genuinely failed one. The "at least one" is critique F3: a workflow
  auto-cancelled *before* its jobs were created reports an EMPTY job list, not
  a list of cancelled jobs, and "no job failed" is a claim about job-level
  evidence. An empty (or approval-only) snapshot therefore falls through to the
  ordinary `WORKFLOW_FAILURE` classification and stays a failure — the same
  fail-closed direction as an unreadable job list, and the CircleCI form of the
  September-14 hole. It deliberately does **not** require a held approval — CircleCI auto-cancels
  the previous merge's preview when the next merge lands, which produces a
  cancelled workflow with no approval job at all (the operator's own
  observation, and what `587ae98e`'s Merger note recorded independently:
  "canceled at 04:34:53Z, the moment the next merge started its own pipeline
  at 04:35:09Z: supersession, not a failure").
* `non_blocking = manual_hold_success | cancelled_no_failure` replaces
  `manual_hold_success` at all three existing decision points (the `failed`
  tuple, the all-success check, the pending pick). No new classifier, no new
  table, no new outcome value.
* A resolved pipeline that only got there because a workflow was cancelled
  records the reason `no workflow failed (1 canceled without a failed job)`
  rather than `all workflows succeeded`; the per-workflow evidence line reads
  `… canceled without a failed job`. The manual-hold wording is unchanged.

Fail-closed is preserved exactly where it already was: if the job list cannot
be read, the cancelled workflow stays a failure (the existing `except
CircleCiError: continue`), because "no job failed" is only ever claimed from a
complete snapshot.

### 2. Resolution of an existing row — `ci-settle`, no new command

`CiSettlementTick.tick_project` gains one step **before** the reconciliation
(it must run first: a stored failure short-circuits `reconcile_at_intake` with
zero CI calls, so a false failure left in place holds the project's every
other merged item unreconciled for another whole tick):

1. `CiWindow.stopped_failed_items(project)` — one local query: the `failed`
   rows whose recorded reason ends in `canceled`/`cancelled`. A project with
   none pays nothing and asks no provider.
2. `CiWindow.recheck_stopped_failure(project, sha)` — re-reads every
   configured authority through the same ports the reconciliation uses, and
   returns the fresh verdict. Read-only; the stored reason is only ever the
   candidate filter, never the proof.
3. `ReviewService.reclassify_stopped_ci_failure(project, sha)` — one
   transaction:
   * `CiWindow.resolve_stopped_failure_in`: ledger `failed` → `resolved` with
     the fresh verdict's own reason, journaling
     `ci_window.stopped_failure_reclassified`. `packet_json` is kept (durable
     evidence of what was once claimed; every reader of it is state-scoped).
   * `_restore_stopped_ci_escalation_in`, only when the false failure had
     already reached the Builder: review `qa_rejected` → `merged` under its
     original merge sha (`review.ci_reclassified`), issue `in_development` →
     `post_merge_acceptance` with its Linear projection intent journaled (never
     executed here), and the outstanding `ci_failure` correction resolved
     through `lead_outbox.resolve_correction_by_recovery_in` with reason
     `ci_cancelled_reclassified`.

4. `CiWindow.corrected_stopped_failed_items(project)` — critique F2's second
   pass, over the SAME false failure one ledger state later.
   `_supersede_failure_with_newer_head` runs at the top of
   `reconcile_at_intake`, i.e. at every candidate intake and not only on the
   `ci-settle` cadence, and moves a false `failed` row to `corrected` as soon
   as any newer head lands on the branch — which on the live database usually
   beats the settlement pass. Step 1 can never see those rows, yet the
   escalation each raised stays live with nothing able to clear it. This is one
   local query, asks no provider, and never touches the ledger (`corrected`
   already means "not blocking"). Its proof is the failure packet the row
   deliberately retains, read by
   `circleci.packet_evidence_proves_no_job_failed`, which applies the SAME rule
   `check()` applies live — every non-success workflow cancelled, no actionable
   job at a failing verdict — to the preserved job-level snapshot. Fail-closed
   on evidence that is truncated, unparseable, names an uncancelled workflow,
   names a job that ran to a failing verdict, or names no job at all.
   `ReviewService.restore_corrected_stopped_ci_escalation` then runs
   `_restore_stopped_ci_escalation_in` alone, in one transaction, after
   re-proving the row on that same connection
   (`require_corrected_stopped_failure_in`). Reported separately on the tick as
   `restored_escalations`, because "reclassified" would wrongly name a ledger
   row that was cleared by a newer head long ago.

Everything else follows from existing passes on the same tick: the repair wake
retires through `_retire_non_actionable_repairs` (its merge sha is no longer
among `failed_items`), and the restored review settles through the unchanged
`settle_ci_outcomes`, which returns the writer to fable — for the `corrected`
half through the ledger lineage it already follows
(`successful_successor` → the resolved newer head).

### The operator command

```
hermes-orchestrator ci-settle --project pr2-reboot --json
```

That is the whole repair. `reclassified_failures` lists the ledger rows it
resolved, `restored_escalations` lists the already-`corrected` merges whose
Builder escalation it undid, and `reclassification_refusals` lists
`(merge_sha, code)` for every cancelled-shaped row it declined to touch, so
"did it clear, and if not why" is answered by the command's own output.

A Builder whose correction this pass retired sees `CORRECTION_NOT_ACTIVE` on
their next `candidate submit <issue> --correction <id>` (critique F8 — the
accepted trade: no lease fence, see "What is deliberately not reused"). The one
query that tells them why, rather than leaving them to guess, is the resolution
reason this pass writes:

```
sqlite3 -readonly .../state.db \
  "select correction_id, state, resolution_reason from lead_corrections
   where resolution_reason = 'ci_cancelled_reclassified'"
```

`resolution_reason = 'ci_cancelled_reclassified'` (also on the
`lead_correction.resolved` event) means exactly: the merge was never broken,
there is nothing to fix, and the issue has already moved on.

For the row the issue names: `dac8061bf70f` and correction `bc56078d` were
already settled before this work began (the ledger row went `corrected` /
`superseded by newer integration head 16338c70…` at 02:17Z, and the correction
was resolved at 22:03Z by the Builder's replacement candidate — the wasted
rework this issue exists to prevent). The same command resolves the live
successors of that row, which at the time of writing is `e0904c915c8b`
(PR #3716, `failed`, wake `delivered`, not yet escalated). Rows in the
already-consumed shape (`587ae98e`: correction resolved, review still
`qa_rejected`) resolve the ledger row only and leave the review and issue to
the path that consumed them.

## What is deliberately not reused, and why

`restore_escalated_ci_repair_founder_in` (INFRA-375) is the closest existing
undo of an escalation, and its identity proofs are mirrored here — resolve the
review by the `review.ci_escalated` event that names the exact merge sha (never
"the newest qa_rejected row"), refuse on more than one match, prove exactly one
outstanding `ci_failure` correction for the issue, and resolve it through the
recovery path, which itself refuses while any replacement candidate holds an
active reservation. What is **not** reused is its worktree-lease fence
(`transfer_writer_in` fable→sol, `observe_head`/`observe_clean`,
`FableWriterLiveRefused` and its quiesce request). That fence exists because
that recovery hands custody of a corrective merge to Sol. Here there is no
corrective work and no custody to move: escalation already returned the writer
to fable, it stays there, and the restored review's ordinary CI settlement
returns it to fable again. Reusing the fence would mean transferring a lease
this operation has no use for, and importing the quiesce-request machinery to
handle its refusal.

**The residual risk that buys, stated as a decision rather than hidden:** a
Builder that has acknowledged the correction and started reworking in a clean
checkout is not detected by this path (an active *reservation* is — that is a
durable row, and it refuses with zero writes). That Builder's rework becomes
pointless the moment the correction resolves, which is the correct outcome:
there was never anything to fix. Nothing of theirs is destroyed — their
checkout is untouched — and their eventual submit refuses through the ordinary
supported path because the correction is no longer outstanding. If you would
rather that case refuse instead, the fence is the mechanism and it is one
call; say so and it goes in.

## GitHub Actions (`github.py`) — analysed, unchanged

`_CHECK_RUN_FAILURE_CONCLUSIONS` contains `cancelled` too, so the same class of
false failure is reachable through the GitHub Actions authority (a
`cancel-in-progress` concurrency group is the exact analogue of CircleCI's
auto-cancel). It is left alone for two reasons, and this is a judgement worth
a second opinion:

1. The incident is not reachable through it — `pr2-reboot` declares CircleCI as
   its only authority (evidenced above by the single-authority reason string).
2. The CircleCI rule is safe because it is proven from **job-level** evidence
   inside the cancelled workflow. A check run has no such sub-structure: a
   cancelled *required* check (lint, unit, typecheck — the very authority
   INFRA-333 added after the September 14 incident) would have to be called
   green on no evidence at all. That is a different, riskier change than this
   issue's boundary ("treat it as not-a-failure when no job in the pipeline
   actually failed"), so it is named here rather than smuggled in.

If a cancelled GitHub check run does start producing false failures, the honest
fix is a separate issue and probably a different rule (e.g. cancelled + a later
successful re-run of the same check-suite lineage).

That follow-on issue must also name **`stale`** (critique F9), the other
conclusion in `_CHECK_RUN_FAILURE_CONCLUSIONS` that does not report a failing
verdict. `github.py:2593-2599` documents it as GitHub's own marker for a check
run *superseded by a newer check suite for the same head* — the exact analogue
of CircleCI's auto-cancel, and a **stronger** case than `cancelled`, because
GitHub itself asserts the supersession rather than requiring the job-level
evidence a check run cannot provide. It is named here rather than changed here
for the same reason `cancelled` is: `pr2-reboot` declares CircleCI as its only
authority, so neither is reachable through the incident this issue exists for,
and widening the GitHub classifier on no live evidence is a different change.

## Review contract (`docs/review-contract.md`)

### Operation A — classification at the CI tick

* **Entry point.** `CircleCiStatusAdapter.check(slug, branch, merge_sha)`,
  called by `CiWindow._reconcile` for every unresolved item, at the intake
  boundary and on the `ci-settle` cadence.
* **State change.** None — the adapter is pure. The state change it decides is
  `ci_window._transition`'s existing one: a `failure` verdict writes
  `ci_merge_ledger.state='failed'` + `packet_json`; a `success` verdict writes
  `state='resolved'`. INFRA-446 changes only which verdict a cancelled
  workflow produces.
* **Identity checks.** Pipeline chosen by exact revision and newest
  `created_at`; workflows bound to that pipeline id; jobs bound to that
  workflow id. The cancelled rule reads only the statuses of the jobs it
  fetched for that exact workflow.
* **Retry / recovery.** Read-only and stateless: every re-read of an unchanged
  pipeline yields the identical verdict. An unreadable job list leaves the
  pre-existing failure verdict (fail-closed), and the next tick re-reads it.
* **Refusal.** A cancelled workflow with any genuinely failed actionable job
  is a failure, unchanged, with the same reason and evidence as before. A
  cancelled workflow whose jobs cannot be read is a failure, unchanged.
* **Cases tested.** cancelled-only (live `587ae98e` payload); cancelled +
  failed job (live `a7f91c6c` payload); failed-only; auto-cancelled with no
  approval job; cancelled with unreadable jobs; on_hold + held approval +
  cancelled job (the P3 fall-through); a cancelled workflow beside a separately
  failed workflow in the same pipeline; **cancelled with ZERO jobs** and
  **cancelled with only a cancelled approval job**, both of which stay
  failures (critique F3); and **cancelled with a still-`running` actionable
  job**, which classifies success (critique F11).
  **F11, stated as a decision rather than left implicit:** that last case is
  fail-**open** on a non-terminal snapshot, and it is deliberate. The
  alternative writes a durable `failed` row — and a Builder correction — for a
  cancel-propagation race between the workflow row and its job rows, which
  re-creates the exact bug this issue removes. Nothing whitelists statuses to
  get there: `canceled` is in `WORKFLOW_FAILURE`, so excluding it from the
  non-blocking set produces `failure`, not `nonterminal`.
  **Skipped:** an approval-typed job carrying `failed`/`unauthorized` — the
  existing classification has always ignored approval jobs when looking for
  actionable failures, and CircleCI does not produce those statuses for an
  approval job; this change keeps that rule rather than widening it.

### Operation B — the resolution (`ci-settle`)

* **Entry point.** `cli.main(["ci-settle", "--project", …])` →
  `CiSettlementTick.tick_project` → `_reclassify_stopped_failures` →
  `ReviewService.reclassify_stopped_ci_failure` for a `failed` row, and →
  `ReviewService.restore_corrected_stopped_ci_escalation` for an
  already-`corrected` one (critique F2). The daemon runs the same tick on its
  cadence, so the repair is also automatic.
* **State change (one transaction).** `ci_merge_ledger` row `failed` →
  `resolved` (reason = the fresh verdict) + one
  `ci_window.stopped_failure_reclassified` event; and, only for an escalated
  failure, `reviews` `qa_rejected` → `merged` with `projection_json` rewritten
  to `after_merge(issue)` + `review.ci_reclassified`, `admitted_issues`
  `in_development` → **the state the escalation moved it out of** (+ its queue
  event), one `external_effects` projection intent, and `lead_corrections`
  `pending`/`acknowledged` → `resolved` + `lead_correction.resolved` (+ the
  rework packet settlement `resolve_correction_by_recovery_in` already
  performs). Nothing else is written; the worktree lease is not touched.
  The already-`corrected` half writes exactly the second group and **nothing**
  of the first: the ledger row, its reason and its packet are byte-identical
  afterwards.
  * Critique F4: `projection_json` is part of the inverse, not cosmetic.
    Escalation wrote `after_rejection` onto the review row, and
    `_reconstruct_missing_after_merge_intents` takes its target from
    `record.projection` — so a restored review whose after-merge effect row was
    lost would journal and project `In Development` while transitioning the
    issue to Done.
  * Critique F5: `review.ci_escalated` now records `prior_issue_state`, the
    state escalation moved the issue out of, so the restore is the exact
    inverse instead of always writing `post_merge_acceptance` — escalation
    accepts six source states, and the live `1ALL-3316` event reads `from:
    done, reason: ci_escalated`. An issue escalated from `done` no longer has
    to re-earn its acceptance. Escalations journaled **before** that key
    existed carry no prior state, and those are exactly the live backlog this
    repairs; they restore to `post_merge_acceptance`, which is the safe
    re-entry point: it is the state a proven merge lands in, it is outside
    every dispatchable filter (`list_ranked` selects only queued/blocked), so
    the issue can never be re-seated as new development work, and it is the one
    post-merge state whose forward path — the acceptance pass — re-derives its
    own verdict from the issue's acceptance predicates instead of assuming one.
    Guessing `done` would skip that; landing here at worst re-runs it.
* **Identity checks.** Ledger row by `(project_key, merge_sha)` and CAS'd on
  `state='failed'`; the review by the `review.ci_escalated` event whose payload
  names that exact merge sha (more than one distinct review refuses), re-read
  as `qa_rejected` for its own original merge sha and CAS'd on both; the
  correction by `(project_key, issue_id, source='ci_failure')` in an
  outstanding state (more than one refuses), then by full identity
  (`issue_id`, `branch`, `reviewed_sha`, `payload_sha256`) inside
  `resolve_correction_by_recovery_in`.
* **Retry / recovery.** A replay refuses `not_failed` at the re-check, before
  any provider is read and before any write — proven by asserting an unchanged
  event count and zero further CI calls on the second tick. A crash between
  the ledger CAS and the correction retirement cannot leave a hybrid: they are
  one transaction, and a rollback restores the `failed` row, so the next tick
  simply retries the whole thing. A crash after commit but before the Linear
  projection is replayed by the existing `reconcile_returned_projections`
  sweep, the same one `escalate_ci_failure_in` relies on — but **only because
  critique F1 added `ci-reclassified` to that sweep's live-kind tuple**
  (`reviews.py`, beside INFRA-375's `ci-recovered`). Without it the intent was
  selected, found not to be a live kind, and **completed without ever being
  projected**: the queue read `post_merge_acceptance` while Linear kept the
  escalation's `In Development`, and only a hand repair in Linear could close
  it — the exact outcome the INFRA-375 comment above that tuple warns about.
* **Refusal behaviour (typed, zero writes).** `StoppedFailureRefused.code` ∈
  `no_ledger_row`, `not_failed`, `not_corrected`, `reason_not_cancelled`,
  `observation_error`, `verdict_not_success`, `competing_mutation`,
  `ambiguous_escalation`, `ambiguous_correction`, `escalation_not_restorable`;
  `not_corrected` is the already-`corrected` half's own precondition, and for
  that half `reason_not_cancelled` means "the retained packet does not prove a
  cancellation with no failed job". `no_authority` is **gone** (critique F6):
  it could not occur — `CiSettlementTick` gates the whole pass on
  `has_any_authority` over the same `ci_policy` `recheck_stopped_failure`
  re-derives from, and no test ever produced it. The caller's gate is the
  single owner; a direct caller that bypasses it now gets the ordinary
  "nothing proves this green" nonterminal verdict, which
  `resolve_stopped_failure_in` already refuses as `verdict_not_success`;
  plus `CorrectionRecoveryRefused` from the reused recovery path (notably: an
  active replacement reservation). Every refusal before the CAS writes
  nothing; `competing_mutation` raises inside the caller's transaction, whose
  rollback leaves nothing. A refusal is reported on the tick's report and never
  stops the other rows or the rest of the tick — the row keeps its `failed`
  state, its packet and its repair wake, and the ordinary repair path owns it.
* **Cases tested.** cancelled-only, not yet escalated → resolved, wake
  retired, review settled, replay a no-op; cancelled-only, already escalated →
  ledger + review + issue + correction settled in one transaction, replay a
  no-op; already-consumed escalation → the ledger row resolves and the review
  and issue are untouched; cancelled-shaped row whose re-read still fails
  (a genuinely failed job) → `verdict_not_success`, byte-identical row,
  unchanged event count, wake still delivered; an ordinary `workflow build-test
  failed` row → not even a candidate, no provider call at all; window-level
  refusals `no_ledger_row` / `not_failed` / `reason_not_cancelled` /
  `observation_error` / `verdict_not_success`, each asserted to make no
  provider call or no write; `competing_mutation`, driven by moving the row out
  of `failed` between the verdict and the CAS (a single-connection stand-in for
  the two-writer race — the CAS is `WHERE state = 'failed'`, so the losing
  writer is the one whose `rowcount` is 0 either way); and the whole thing
  through `cli.main`.
  Critique F7 added the three that had none, each asserting zero writes and an
  unchanged event count: `ambiguous_escalation` (two `review.ci_escalated`
  events for one merge sha — the aggregate/stacked shape, where escalation's
  own lookup picks "the newest **merged** review for origin_sha" and a second
  one can escalate the same merge after the first went `qa_rejected`),
  `ambiguous_correction` (an `acknowledged` plus a `pending` ci_failure
  correction for one issue — `deliver_in` dedups only on a **pending** row), and
  `escalation_not_restorable` (the review moved out of `qa_rejected` with the
  correction still outstanding — the load-bearing one: it is the only thing
  that stops a Builder who already submitted a rework).
  Critique F2's half adds: an already-`corrected` cancelled-only row whose
  escalation is restored without the ledger row, its reason or its packet
  changing and with **zero provider calls**; and the negative case that decides
  the whole pass — an already-`corrected` row whose retained packet names the
  live `a7f91c6c` failed job, which is not a candidate at all. The packet
  reader itself is unit-tested against the real live evidence strings in both
  formats the packet writer has ever produced, plus the truncated live
  `3846109a` row, an unreadable job list, an empty snapshot and a failed
  workflow.
  **Skipped:** the interrupted-external-action case (a crash after commit,
  before the Linear projection) — the intent is journaled here and never
  executed, and `reconcile_returned_projections` already owns replaying exactly
  that shape for `escalate_ci_failure_in` and for INFRA-375's recovery.

## Coordinator acceptance clause: "classified 'superseded', never 'failed'"

The Coordinator's Linear comment `af2930bf` adds a clause the rest of these
notes did not reference (critique F10): "a head whose preview was cancelled by
a later merge on the same branch is classified **'superseded'**, never
'failed', and produces no correction."

That clause is met, and the reason string **is** the classification it asks
for. Such a head now takes the non-blocking path: `state = 'resolved'` with the
reason `no workflow failed (1 canceled without a failed job)`, no failure
packet, no `ci_failure` correction and no repair wake. "Never failed, no
correction" is exactly what the ledger records.

What is deliberately **not** done is reusing the literal word `superseded`,
because this codebase already owns it for something else: `state = 'corrected'`
with reason `superseded by newer integration head <sha>` is the
successor-bound closure `_supersede_failure_with_newer_head` writes, and there
are **40 such rows live**. Those two facts are not the same — one says "this
pipeline decided nothing", the other says "a later merge's green pipeline
answered for this one" — and a reader who greps `superseded` must keep getting
the successor-bound set. If the Coordinator wants the literal token, the place
for it is a new distinct value, not an overload of the existing one; say so and
it goes in.

## Known residue

* An `escalated` CI-repair wake is not retired by this path. The
  `CiRepairPort` protocol `ci_settlement` talks to has no escalated→retired
  transition (only INFRA-375's custody recovery has one, in `codex_merger`,
  which this module deliberately never imports), and the row is inert once its
  ledger row is no longer `failed`: nothing dispatches it and every consumer of
  it re-checks the ledger. Adding a protocol method for it belongs with
  whatever next needs it. Concretely (critique Q3): the live `pr2-reboot`
  backlog carries `escalated` repair wakes that nothing will ever tidy —
  cosmetic, and named here so the next reader does not mistake them for
  pending work.

## Critique (e4925373) disposition

`artifacts/agent-orchestration/infra446-critique-e4925373.md`, all eleven
findings, each applied or answered.

| id | severity | disposition |
| --- | --- | --- |
| **F1** | Blocker | **Applied.** `"ci-reclassified"` added to the live-kind tuple in `reconcile_returned_projections`; the escalated settlement test now drives the sweep and asserts the effect is replayed, lands in `acceptance.linear.effect_ids`, projects `("ENG-9", "Done", "operator")` and completes. Without it every escalated reclassification left Linear on `In Development`. |
| **F2** | Major | **Applied** (lead decision: implement, not defer). New `CiWindow.corrected_stopped_failed_items` + `require_corrected_stopped_failure_in`, `circleci.packet_evidence_proves_no_job_failed`, `ReviewService.restore_corrected_stopped_ci_escalation`, and a second loop in `CiSettlementTick._reclassify_stopped_failures` reported as `restored_escalations`. Ledger untouched, no provider read, proof is the retained packet, strictly fail-closed. Live dry-run below. |
| **F3** | Major | **Applied.** `if workflow.status == "canceled" and actionable:`. Two tests (zero jobs; only a cancelled approval job) — both now `failure`. All four live cancelled-only payloads and the no-approval auto-cancel still classify `success`, re-verified against the `.backup` packets. |
| **F4** | Minor | **Applied.** The restore's UPDATE writes `projection_json = after_merge(issue)`, asserted as `Done` on the restored review. |
| **F5** | Minor | **Applied.** `review.ci_escalated` records `prior_issue_state`; the restore returns the issue there. Two tests: the recorded path (escalated from `done` → restored to `done`) and the pre-existing-event path (key absent → `post_merge_acceptance`, with the reason that is the safe re-entry point stated in Operation B above). |
| **F6** | Too-defensive | **Applied.** The `no_authority` raise and its code are gone. The unreachable case is answered with the ordinary nonterminal "nothing proves this green" verdict rather than a tenth code, so the method stays total without re-adding the guard. Net: nine codes, one added (`not_corrected`) for F2's own precondition, one deleted. |
| **F7** | Minor | **Applied.** Three tests, one per code, each asserting zero writes and an unchanged event count. |
| **F8** | Note (decision) | **Accepted as recommended** — no lease fence. The operator-command section now names the `resolution_reason = 'ci_cancelled_reclassified'` query a refused Builder greps to self-diagnose. |
| **F9** | Note | **Applied.** `stale` is named in the GitHub Actions section, with why it is the stronger case and why it is still not changed here. |
| **F10** | Minor | **Answered** — new section above. The reason string is the classification; the literal `superseded` was not reused because it names the successor-bound `corrected` state (40 live rows). Coordinator confirmation, not code. |
| **F11** | Note | **Applied.** One paragraph in Operation A's tested cases and one test: a cancelled workflow with a still-`running` actionable job classifies success. No status whitelist. |

### F2 verified against the live database (read-only)

Method: `sqlite3 -readonly .../state.db ".backup <scratch>/state.db.backup"`,
then this tree's own `packet_evidence_proves_no_job_failed` and the exact SQL
of `corrected_stopped_failed_items` /
`_stopped_ci_escalation_is_outstanding` / `_restore_stopped_ci_escalation_in`
run against that copy. The live file was never opened for writing and no tick
was executed against it.

**Result: `ci-settle --project pr2-reboot` on this tree restores 0 of the 7
issues the critique named, and the critique's count of 7 does not survive
reading the packets.** Both reasons are durable facts, not timing:

1. **Six of the seven are not false failures.** `1ALL-3282` (`a7f91c6c`),
   `-3475` (`9601b1f8`), `-3360` (`a900cc05`), `-3359` (`feaf5958`), `-3358`
   (`91cefa06`) and `-3208` (`0e8e19d8`, and its other merge `db53e41a`) all
   retain a packet that names `job Update Platform Preview Deployment (…)
   **failed**` — the live `a7f91c6c` shape the candidate has always treated as
   a genuine failure. The critique's table joined on the ledger *reason*
   (`superseded by newer integration head …`), which after supersession no
   longer describes the original verdict at all; the packet does. Those six are
   correctly **not** candidates, and their Builders are still owed those
   corrections. (`1ALL-3208` would additionally refuse `ambiguous_correction`:
   it holds two outstanding `ci_failure` corrections.)
2. **The one genuine candidate is refused, correctly.** `1ALL-3316` /
   `e038865b` is the only escalated merge whose packet proves a cancelled-only
   failure while a `ci_failure` correction is still `acknowledged`. Its issue
   is no longer `in_development`: its own event stream reads
   `issue.transitioned {from: in_development, to: done, reason: "linear status
   Done"}` at `2026-09-20T17:10:50Z`, an out-of-band Linear reconciliation
   after the escalation. `_restore_stopped_ci_escalation_in` therefore refuses
   `escalation_not_restorable` with zero writes — the escalation is not where
   escalation left it, and that contradiction is never resolved by guessing.
   Had this pass existed before that reconciliation, it would have restored
   this issue.

Scope of the scan, for completeness: `pr2-reboot` has 12 `corrected` rows whose
retained packet proves a cancelled-only failure, of which 1 still has an
outstanding escalation (the case above); `agent-orchestration` has 0. One
`failed` row remains — `84f5335dbad4` (PR #3718), packet cancelled-only, never
escalated — which is the *first* pass's candidate and needs a live CircleCI
read, so it is not decidable offline.

Two things this establishes, and they point in opposite directions. The
critique's live-backlog argument for F2 was overstated: only one of its seven
rows is a false failure at all. But the mechanism it asked for is still the
right one — without it, the single true candidate could not have been reached
by any supported command even while it *was* restorable, and every future
false failure will reach `corrected` before `ci-settle` sees it for exactly the
same reason. The remaining live residue — seven `acknowledged` ci_failure
corrections against issues that Linear has since moved to `done`, six of them
for genuinely failed previews — is an inconsistency this issue does not own and
must not paper over.


## Correction 850aca1f — the cancelled rule is a positive list

**What was wrong.** The cancelled-workflow rule shipped as a *deny-list*: a
cancelled workflow was "not a failure" when no actionable job was in
`_HELD_FAILURE_STATUSES` (= `_JOB_FAILURE` minus `canceled`). A deny-list can
only exclude statuses somebody enumerated, and `_JOB_FAILURE` never listed
`terminated-unknown` — CircleCI's terminal "the job died and the platform
cannot say why" job status. So a cancelled workflow whose only actionable job
ended `terminated-unknown` classified

```
success | no workflow failed (1 canceled without a failed job)
```

on the candidate, where the base tree classifies `failure | workflow Preview
Deployment (Platform) canceled`. That is a merge whose preview job died being
recorded `resolved`.

**The fix, and why this one.** The branch now decides on a *positive* list,
`_CANCELLED_NO_FAILURE_JOB_STATUSES`, the same shape the manual-hold twin two
lines below has always used (`_HOLD_SUCCESS_JOB_STATUSES`). A cancelled
workflow is not a failure only when **every** actionable job is in that list;
anything else — any terminal non-passing status, named here or not, now or in
some future CircleCI release — keeps the workflow a failure. The alternative
the packet offered (add `terminated-unknown` to `_JOB_FAILURE`) fixes this one
status and leaves the same hole open for the next one, and it would also widen
`_HELD_FAILURE_STATUSES`, changing the `on_hold` path this packet says must
stay as it is. This correction *deletes* a check-by-enumeration rather than
extending one.

**The list, enumerated.**

```
_CANCELLED_NO_FAILURE_JOB_STATUSES = _HOLD_SUCCESS_JOB_STATUSES | _JOB_NONTERMINAL
  _HOLD_SUCCESS_JOB_STATUSES = {success, blocked, not_run, canceled}
  _JOB_NONTERMINAL           = {running, queued, not_running, on_hold}
```

| status | terminal? | why it is not a failure |
| --- | --- | --- |
| `success` | yes | the job passed. |
| `blocked` | yes | the job never started: an upstream gate held it. |
| `not_run` | yes | the job never ran and now never will. |
| `canceled` | yes | the job was **stopped**, not judged (INFRA-446's whole subject: the auto-cancelled siblings of the next merge's pipeline). |
| `running` | no | still going — no verdict exists yet. |
| `queued` | no | accepted, not started. |
| `not_running` | no | created, not picked up. |
| `on_hold` | no | waiting on a gate. |

The four **non-terminal** entries are the deliberate fail-**open** element, and
they are F11's decision restated, not a new one: a cancel propagates from the
workflow row to its job rows with a lag, so a snapshot taken mid-cancel still
shows the pre-cancel state. Recording a `failed` ledger row — and sending a
Builder a correction — for that race re-creates the exact bug this issue
removes, and none of the four is a verdict about the merged code. `not_running`
and `queued` are named explicitly here because a positive list makes silence
mean "failure"; they are the same fact as `running`, one step earlier.

Everything else stays a failure. Explicitly: `failed`, `error`,
`infrastructure_fail`, `timedout`, `unauthorized`, **`terminated-unknown`**,
and `retried`. `retried` is deliberately on the failure side — that row is a
superseded attempt whose own outcome may well have been a failure, and the
replacement job appears in the same snapshot and speaks for itself; treating
the superseded row as verdict-free would be fail-open on something that did
produce a verdict.

**Evidence completeness (the same correction, one layer down).** The failure
packet used to list only jobs whose status is in `_JOB_FAILURE`, so a
`terminated-unknown` job left **no job line at all** in the durable packet.
`packet_evidence_proves_no_job_failed` (critique F2's offline restore proof)
can only read what the packet recorded, so a cancelled workflow with one
`canceled` job *and* one `terminated-unknown` job would have been "proved" a
false failure and restored. The evidence loop now lists every job that is in
`_JOB_FAILURE` **or** not in `_CANCELLED_NO_FAILURE_JOB_STATUSES`; `canceled`
is in both sets and is still listed exactly as before, so every existing packet
shape is byte-identical. `packet_evidence_proves_no_job_failed` itself is
unchanged and keeps deciding on `_HOLD_SUCCESS_JOB_STATUSES` alone: a
non-terminal job status never reaches a packet, and the stricter list is the
fail-closed direction on the restore path.

**Unchanged.** The Coordinator's accepted ledger state (`resolved`) and reason
string (`no workflow failed (N canceled without a failed job)`) are untouched,
as is `CANCELLED_NO_FAILURE_LABEL`, the `on_hold` / manual-hold classification,
`_JOB_FAILURE` and `_HELD_FAILURE_STATUSES`.

**Review contract — Operation A, delta.** Still pure classification: the
adapter reads bounded CircleCI pages and returns a `CiCheck`. **No writes**, no
new call, no new state, no schema change, no configuration. The only behaviour
that moves is which verdict one cancelled workflow produces, and it moves
strictly toward the base tree's verdict (`success` → `failure`) for job
statuses the deny-list had never named. Retry/recovery, identity checks and the
unreadable-jobs refusal are exactly as recorded in Operation A above. New
tested case: **a cancelled workflow whose only actionable job is
`terminated-unknown` is a failure**, with the deciding job present in the
evidence and the retained-packet proof refusing it.

**Verification.** The Reviewer's probe
(`repro_terminated_unknown.py`, run read-only from a copy) prints
`failure | workflow Preview Deployment (Platform) canceled` on this tree and
`success | no workflow failed (1 canceled without a failed job)` against the
pre-correction source. Every live payload in this file's tests is unchanged:
the four live cancelled-only packets contain only `canceled` job statuses,
which are in the positive list, and the `a7f91c6c` negative case still
classifies `failure`.

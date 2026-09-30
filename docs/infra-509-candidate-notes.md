# INFRA-509 candidate notes (review contract statements)

Per `docs/review-contract.md` section 1, for the one changed operation:
classifying a merged commit's post-merge CI outcome when the only
failing workflow(s) are ones the project has declared non-blocking.

**Revised after pre-submit critique** (five findings, all addressed --
see "Critique fixes" below). The design changed shape between the
original submission and this revision: `non_blocking_workflows` is no
longer a per-call keyword `CiWindow` threads into `check()`; it is now
resolved by `CircleCiStatusAdapter` itself, from the exact
`project_slug` every caller already passes.

## 1. Entry point

`CircleCiStatusAdapter.check(project_slug, ...)` is the ONE shape every
production caller shares:

- `CiWindow._reconcile` (via `reconcile_at_intake`/`reconcile_event`,
  the event-bound intake boundary every merge/review flow drives) and
  `CiWindow.resolve_stopped_failure_in` (the stopped-failure re-read the
  CI-repair custody flow uses).
- `merge.CiStatusEvidence.observe` -- the pr2 founding-aggregate/
  corrective-PR merge gate's CI obligation read (critique F2).
- `reconcile.CircleCiKnownState.known_state` -- the reconciler's
  read-only projection (critique F3).

All three build the identical `f"gh/{repository}"` slug and pass it as
`check()`'s first argument. Because `CircleCiStatusAdapter` now resolves
its own `non_blocking_workflows(project_slug) -> frozenset[str]`
callable (constructed once, at adapter-construction time, from
`settings.projects[*].ci_non_blocking_workflows` keyed by
`f"gh/{project.github_repo}"`), every one of these callers gets the
non-blocking behavior with ZERO caller-side changes -- `ci_window.py` is
now byte-for-byte unmodified by this candidate. The construction sites
are `merge_flow.build_merge_flow` (the merge window's own adapter) and
`runtime.open_runtime` (the reconciler's `CircleCiKnownState` adapter).

## 2. State change and side effects

When every actually-failing workflow's name is in the project's
configured list (and that workflow did not simply succeed -- critique
F4), `CiCheck.outcome` is `"success"` (previously `"failure"`) for that
pipeline read. Every downstream caller then takes whatever its OWN
pre-existing success path already does -- `CiWindow._reconcile`
transitions the ledger row `unresolved -> resolved` via `_transition`
(same transaction, no new table/column/event); `CiStatusEvidence`
reports `EVIDENCE_SUCCESS` for the `MERGE_OBLIGATION_CI` obligation the
pr2 founding-aggregate gate already reads; `CircleCiKnownState` reports
`"success"` from its read-only projection. Nothing new is written
anywhere; the only change is which `CiCheck.outcome` string the shared
adapter returns.

## 3. Identity and revision checks

Unaffected. Every caller's own identity/CAS mechanics are untouched (no
caller changed at all). Inside the adapter, the only new comparison is
a pure, pre-write classification: `workflow.name in
non_blocking_names` (an exact string membership test), evaluated FIRST
in the per-workflow loop so a listed workflow is excluded from every
job-level classification below it too (critique F1 -- see "Critique
fixes").

## 4. Retry and recovery

Idempotent, unchanged. `check()` stays a single-shot read with no
external effect; a replayed reconciliation of the same merge_sha reaches
the same classification and the same downstream handling every caller
already had.

## 5. Refusal behavior

For a failure NOT confined to the declared list, nothing changes: the
existing `"failure"` classification and every downstream refusal path
(the `failed` ledger transition + correction packet in `CiWindow`, the
`EVIDENCE_FAILURE` obligation in the pr2 gate) are reached exactly as
before -- proven by `test_unlisted_workflow_failure_still_opens_a_correction`
/ `test_adapter_non_blocking_list_does_not_shield_an_unlisted_workflow`.
The non-blocking declaration is a narrow, per-name allowlist keyed on
`Workflow.name`, never a blanket suppression of failures.

## Applicable cases (section 2)

| Case | Status |
| --- | --- |
| Normal success | Covered twice -- `test_adapter_declared_non_blocking_workflow_failure_is_not_a_failure` (`tests/test_circleci.py`) and `test_non_blocking_workflow_failure_settles_with_no_correction` (`tests/test_ci_window.py`, through `CiWindow.reconcile_at_intake`): a schema-shaped pipeline/workflow fixture (distinct pipeline/workflow ids, a `created_at` date field) whose only failure is the declared Mission-Control-shaped workflow settles success/`resolved` with no correction packet, and never fetches that workflow's job list at all. |
| Duplicate or replay | Skipped -- `check()` stays a pure read; no new durable identity or write path was introduced. |
| Stale input | Skipped -- no revision/token/sha comparison was introduced; `ci_non_blocking_workflows` is an ordinary configured tuple, not a durable input a caller can present stale. |
| Interrupted external action | Skipped -- no new external effect boundary. |
| Competing mutation | Skipped -- no caller's CAS/claim guard was touched. |
| Follow-on lifecycle transition | Implicit, not separately tested -- `resolved` is the same terminal state every other success reaches, so the window reopens exactly as before. |
| Failure NOT confined to the list | Covered -- `test_unlisted_workflow_failure_still_opens_a_correction` / `test_adapter_non_blocking_list_does_not_shield_an_unlisted_workflow`. |
| Listed workflow canceled behind an already-failed job | Covered (critique F1) -- `test_adapter_non_blocking_workflow_canceled_after_a_failed_job_succeeds` and `test_non_blocking_workflow_canceled_after_a_failed_job_still_settles`: the exact INFRA-446 auto-cancel recurrence (the next merge's landing cancels the previous merge's preview workflow) never resurrects a failure for a listed workflow. |
| Listed workflow on_hold behind an already-failed job | Covered (critique F1) -- `test_adapter_non_blocking_workflow_on_hold_with_a_failed_job_succeeds`: `held_failing` (the mechanism that exists specifically to unhide a failure behind a pending approval) never even sees a listed workflow. |
| Listed workflow that actually succeeded | Covered (critique F4) -- `test_adapter_non_blocking_workflow_that_actually_succeeded_carries_no_note`: an all-green pipeline still reads plain "all workflows succeeded", never a note naming a workflow nothing was wrong with. |

## Existing-pattern search (section 5)

Searched for how the codebase already represents "a non-success
workflow outcome that is not a failure of the merged code" before
adding a third case. Found `manual_hold_success` and
`cancelled_no_failure` (`circleci.py` ~560-650): both are workflow-id
sets folded into one shared `non_blocking` set that the failure
exclusion, the nonterminal-pending predicate, and the all-success check
all read, with a matching evidence-label helper (`_non_blocking_label`).
This candidate's `project_non_blocking` set is a third member of the
exact same `non_blocking` union and the exact same `_non_blocking_label`
helper (extended with one more branch), rather than a parallel
allowlist, a new classification enum, or a second `non_blocking`-shaped
mechanism. No new table, state field, retry/poll loop, cache, or
derived-value computation was added.

Also searched for how the codebase already threads a per-project
CircleCI policy into a shared adapter/port before the critique redirected
this candidate away from a per-call keyword: found `ci_window.CiWindow`'s
existing `ci_policy: Callable[[str], Any]` (per-`project_key` authority
lookup, resolved once at `CiWindow` construction). The critique's
resolution -- a `Callable[[str], frozenset[str]]` resolved once at
`CircleCiStatusAdapter` construction, keyed by `project_slug` -- is the
same shape one level lower, at the one collaborator every caller
actually shares, rather than threaded per-call through each caller.

## Critique fixes (pre-submit review on 84d5f467)

- **F1 (HIGH):** `held_failing` was never filtered by the non-blocking
  set, so a listed workflow canceled behind an already-failed job (the
  INFRA-446 auto-cancel recurrence), or on_hold behind one, still
  returned `"failure"`. Fixed by excluding a listed workflow from the
  per-workflow loop entirely (`if workflow.name in non_blocking_names:
  continue`, evaluated first) -- it never reaches `held_failing`,
  `manual_hold_success`, or `cancelled_no_failure`, and its jobs are
  never fetched. Tests added: `test_adapter_non_blocking_workflow_
  canceled_after_a_failed_job_succeeds`, `test_adapter_non_blocking_
  workflow_on_hold_with_a_failed_job_succeeds`, and the `CiWindow`-level
  `test_non_blocking_workflow_canceled_after_a_failed_job_still_settles`.
- **F2 (MED-HIGH) / F3:** `merge.CiStatusEvidence.observe` (the pr2
  founding-aggregate/corrective-PR gate) and `reconcile.
  CircleCiKnownState` both call `check()` too, and a per-call keyword
  only `CiWindow` threaded would have left an MC-only failure still
  refusing those merges. Fixed with ONE shape for every caller: the
  adapter resolves non-blocking names itself from `project_slug`
  (`CircleCiStatusAdapter(client, non_blocking_workflows=<callable>)`),
  so `ci_window.py` needed no changes at all, and `merge.py`/
  `reconcile.py` needed none either -- both already call the same
  `check()`. Wiring moved to the two places that actually construct a
  `CircleCiStatusAdapter`: `merge_flow.build_merge_flow` and
  `runtime.open_runtime`.
- **F4 (LOW):** a listed workflow is now added to `project_non_blocking`
  only when its status is NOT already `WORKFLOW_SUCCESS`, so an
  all-green pipeline still reads `"all workflows succeeded"`. Test:
  `test_adapter_non_blocking_workflow_that_actually_succeeded_carries_
  no_note`.
- **F5 (LOW):** the signature-probe helper (`_port_supports_non_blocking_
  workflows`) is gone -- it existed only to guard the per-call keyword
  F2's fix made moot; `ci_window.py` carries no INFRA-509 changes at
  all now.

## Caveat for the operator

`config/projects.example.yaml` was deliberately left unchanged (no
`pr2-reboot`/PR2 entry exists there to extend, per the candidate
boundary). The live `config/projects.yaml` was not touched, as
instructed. To actually stop the Mission Control ECR-cap failures from
opening corrections on pr2-reboot, the operator must add, to the LIVE
`config/projects.yaml`'s `pr2-reboot` project entry:

```yaml
ci_non_blocking_workflows:
  - "Preview Deployment (Mission Control)"
```

(the exact CircleCI workflow name the pipeline reports -- confirm
against a recent pr2-reboot pipeline before relying on it, since this
candidate matches on an EXACT string).

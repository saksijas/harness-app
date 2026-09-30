# INFRA-415 candidate notes: retire a Linear-refused Done -> In Development return

## What already existed (searched before adding anything)

The exact shapes this fix needed were already in the codebase:

* **`ExternalEffectStore.retire(effect_id, reason=...)`** (`linear.py`) --
  the "completed-without-write" quarantine primitive: closes a durable
  `external_effects` row with `{"retired": True, "reason": ...}` instead
  of executing it, releasing its claim with it. `_lifecycle_disposition`
  already calls it whenever a later lifecycle projection supersedes a
  pending one (`reviews.py`). This is the same disposition a
  workflow-refused, permanently-unreachable projection needs; INFRA-415
  reuses it verbatim -- no new table, column or state was added.
* **`_TRANSITION_NOT_ALLOWED`** and **`_legal_status_path`** (`reviews.py`,
  both introduced for INFRA-218 Sol correction d65491fe) -- the regex
  that already parses `LinearClient.project`'s own `"Linear status
  transition X -> Y is not allowed"` message, and the breadth-first walk
  over `linear._ALLOWED_STATUS_TRANSITIONS` that already proves whether
  ANY legal hop sequence reaches a target from a live current status.
  `_apply_after_merge_target` already uses both to walk illegal single
  hops for the post-merge (QA/Done) projection. INFRA-415 reuses the
  identical two primitives for the opposite judgment: when
  `_legal_status_path` proves NO walk exists at all (in this configured
  workflow, that is true if and only if the live current status is
  `Done` -- the only status with zero outgoing transitions in
  `linear._CONFIGURED_STATUS_TRANSITIONS`), the refusal is provably
  terminal, not transient.
* **`_execute_projection_under_claim`** (`reviews.py`) -- already the
  single owning boundary every lifecycle projection (approval,
  acceptance-hold, acceptance-satisfied, ci-escalation, and the
  return-to-lead/`corrections`/`qa-rejected` family this ticket is
  about) crosses to reach Linear, already fail-soft-reports-and-leaves-
  pending on an ordinary failure. This is the ONE place to extend: no
  new retry/backoff/poll loop, no second entry point.
* **`hermes merge-settle --project <key>`** (`cli.py`, no `--review`) --
  already the documented, agent-runnable command that rides
  `ReviewService.resume_settlements` -> `reconcile_returned_projections`,
  the exact recovery boundary `merger-turn` and `submit-review` also
  ride at every intake boundary (`reviews.py`'s own docstring already
  called it "the one command that clears it" before this ticket).

Searched for and found nothing analogous to add: no existing "quarantine
after N attempts" counter/backoff table exists anywhere in the codebase
(grepped for `retry_count`, `attempt`, `backoff` near `external_effects`
and `reviews.py`); the codebase's one quarantine shape is the
completed-without-write `retire`, so option (a) from the issue text
("retire the record with a journaled reason") was taken over option (b)
(a new bounded-retry counter), matching the existing pattern rather than
introducing a second one.

## Scope: family-wide, not return-family-only (post-commit critique)

The check was written into `_execute_projection_under_claim` itself --
the ONE shared boundary every lifecycle projection (approval,
acceptance-hold, acceptance-satisfied, ci-escalation, and the
return-to-lead/`corrections`/`qa-rejected` family the issue reports)
already crosses -- rather than into a wrapper scoped to the
`corrections`/`qa-rejected` effect-id prefix. This was a deliberate
choice, checked explicitly after the first pass landed:

* The judgment `_legal_status_path` makes ("does ANY legal hop sequence
  reach this target from the live current status") does not depend on
  which family asked. `Done` carries zero outgoing transitions in
  `linear._CONFIGURED_STATUS_TRANSITIONS` -- full stop, regardless of
  whether the caller wants `In Development` (the return family) or
  `Review` (the approval family, `_execute_approval_projection` ->
  `_execute_projection_under_claim` with `fail_soft=True`, exactly the
  same fail-soft recovery shape the return family uses). An approval
  whose issue is already `Done` is exactly as permanently stuck as the
  reported return-to-lead bug; scoping the fix to one effect-id prefix
  would leave the identical class of bug live under a different prefix,
  which the review contract's "layered guards for cases that cannot
  occur" / "prefer the correction that deletes a check to the one that
  adds another" guidance argues directly against -- a prefix gate here
  would be a second, narrower copy of the same judgment
  `_legal_status_path` already makes generically, for no discernible
  safety gain.
* No caller anywhere relies on a permanently-unreachable projection
  staying `pending` forever: the pre-existing behavior for such a case
  was already indistinguishable from a bug (identical noisy failure on
  every recovery pass, never resolving), for every family, not only the
  return-to-lead one.
* `test_a_workflow_refused_approval_retires_family_wide`
  (`tests/test_reviews.py`) proves this directly through the real
  approval entry point: a fresh approved verdict on an issue whose live
  Linear status is already `Done` retires with the identical visible
  marker the return family uses, a replay makes no Linear call, and a
  companion case on a second, distinct issue (`In Development ->
  Review`, a reachable single hop) proves an ordinary approval is
  completely unaffected.

## The operation, per `docs/review-contract.md`

**Operation:** `ReviewService._execute_projection_under_claim`'s Linear
mutation attempt. The check is family-wide (see above); this statement
covers both families it is proven against -- the return-to-lead
(`corrections`/`qa-rejected`) family the issue reports, and the
approval family the post-commit critique added coverage for.

* **Entry point.** The real production callers, all unconditional and
  all converging on the same method:
  * `MergerTurnService.handle_turn` (`merger_turns.py`, the `merger-turn`
    daemon tick/CLI) calls `ReviewService.resume_settlements` at its
    intake boundary (three call sites in that file).
  * `MergerTurnService.submit_review` (`merger_turns.py`, the
    `submit-review` intent) calls the same `resume_settlements` at its
    own intake boundary.
  * `hermes merge-settle --project <key>` (`cli.py`) calls
    `ReviewService.resume_settlements` directly -- the documented
    command for this exact recovery boundary.
  * `resume_settlements` (`reviews.py`) calls
    `reconcile_returned_projections` unconditionally, every time, which
    is what actually replays the `corrections`/`qa-rejected` pending
    rows through `_execute_projection_under_claim`.
  * The FRESH (non-recovery) return-family path is
    `ReviewService.reject_from_qa` (`reviews.py`), composed with no
    extra logic by the `qa_reject` hermes-command intent handler in
    `cli.py`, which calls `_return_to_lead` ->
    `_execute_projection_under_claim` directly, the first time a QA
    rejection tries to return an already-`Done` issue.
  * The approval family's entry point is `ReviewService.record_verdict`
    (`reviews.py`) -- called directly by `MergerTurnService`'s atomic
    rework settlement (per `record_verdict`'s own docstring) and
    internally by `complete_review` (the ordinary `submit_review` merge
    path) for every verdict. For an `approved` verdict it calls
    `_project_approved_review` -> `_execute_approval_projection` ->
    `_execute_projection_under_claim` with `fail_soft=True` -- the exact
    same shared boundary and the exact same fail-soft shape the return
    family uses.
* **State change and side effects.** On a `ValueError` from
  `LinearClient.project` whose message matches
  `_TRANSITION_NOT_ALLOWED` AND for which `_legal_status_path(current,
  target.status)` returns `None` (no legal walk exists, ever), the
  pending `external_effects` row for that effect id is completed via
  the EXISTING `ExternalEffectStore.retire(effect_id, reason=...)` --
  same table, same "completed, response.retired=True" shape every other
  retirement in this module already produces -- and the per-issue claim
  taken just before the mutation is released with it (`retire` ->
  `complete` clears `claim_owner`/`claim_expires_at`). Nothing else
  changes: no queue transition, no correction packet, no other row.
  Previously this same failure was caught by the existing fail-soft
  wrapper, printed to stderr, and the row was left `pending` -- which is
  the exact defect (retried identically forever).
* **Identity and revision checks.** Unchanged. The retirement runs
  UNDER the same durable per-issue execution claim
  (`ExternalEffectStore.claim`) every projection already takes before
  its first live Linear call, so a concurrent worker can never race the
  retirement, and the effect id itself (never a heuristic) is the exact
  identity of the intent being closed.
* **Retry and recovery.** A refusal for which a legal walk DOES exist
  (a genuinely resolvable ordering mismatch) is completely untouched --
  it still falls through to the pre-existing `fail_soft`/raise behavior
  exactly as before, so no other projection family's tested behavior
  changes. Only the provably-terminal case retires. Because the check
  runs before the `fail_soft` branch, both the fresh caller
  (`reject_from_qa`) and every recovery replay
  (`reconcile_returned_projections`) converge on the identical terminal
  outcome -- the fresh call no longer raises for this one case either,
  which is a strict improvement (the durable return-to-lead half was
  never blocked on the projection to begin with; now the caller also
  never sees a spurious exception for a projection that could never
  have succeeded).
* **Refusal behavior.** The retirement itself IS the durable diagnostic
  the review contract allows on a refused mutation ("a quarantine
  record... is not a forbidden write when the contract names it"): the
  `response_json` carries `{"retired": true, "reason": "..."}` naming
  both statuses. Zero Linear writes happen for the refused projection --
  proven in the tests below by asserting no new `IssueUpdate` operation
  reaches the fake transport.

## Applicable review-contract cases

| Case | Covered by | Notes |
| --- | --- | --- |
| Normal success | `test_a_legally_reachable_return_still_projects_normally` | An ordinary return (current status `QA`, a direct legal hop to `In Development`) still writes Linear and completes normally -- the new check's `_legal_status_path(...) is not None` branch is a no-op here. |
| Duplicate or replay / "running it twice is harmless" | `test_a_workflow_refused_return_retires_instead_of_retrying_forever` (second half) | A stale pending record (reset to `pending`, mirroring the six known production rows) is retired by ONE `reconcile_returned_projections` pass -- the exact pass `hermes merge-settle --project <key>` runs -- and a second pass is a provable no-op: `()` returned, zero additional Linear reads or writes. |
| Follow-on lifecycle transition / recovery (the reported defect) | `test_a_workflow_refused_return_retires_instead_of_retrying_forever` (first half) | Through the real `reject_from_qa` entry point: a merged, `Done` issue found defective by QA is durably returned (review `qa_rejected`, queue `in_development`) with NO exception, and the refused Linear projection retires with a journaled reason instead of being left pending. |
| Refusal behavior | Both tests above, plus `test_a_workflow_refused_approval_retires_family_wide` | The retired row's response is asserted directly; the ordinary-projection tests assert `response.get("retired") is not True`. |
| Follow-on lifecycle transition (approval family, post-commit critique) | `test_a_workflow_refused_approval_retires_family_wide` | Through the real `record_verdict` entry point: a fresh approved verdict on an issue whose live Linear status is already `Done` retires the `Review` projection with the identical visible marker, a replay makes no Linear call, and a companion case on a second issue proves a reachable approval still projects normally. |
| Stale input | Skipped | This operation has no revision/token/binding beyond the effect id itself (a target-only row); there is nothing "stale" to test independently of the cases above. |
| Competing mutation | Skipped, already covered | Unchanged by this fix -- still the same `ExternalEffectStore.claim` compare-and-set every projection already took; already exercised by `test_every_lifecycle_projection_entry_point_holds_the_claim` and the packet-1/2/3 tests above it in `test_reviews.py`. |
| Interrupted external action | Skipped, already covered | Unchanged crash/replay semantics (journal-before-first-read, claim, idempotent completion); already exercised by the existing `reconcile_returned_projections` recovery tests (e.g. `test_escalation_return_is_recovered_once_after_a_crash_before_projection`). |

## Tests added

`tests/test_reviews.py`:

* `test_a_workflow_refused_return_retires_instead_of_retrying_forever` --
  drives `acceptance.service.reject_from_qa("ENG-9", ...)` (the real
  `qa_reject` intent's service method) against a REAL `LinearClient`
  wired over a fake transport (`_claimed_transport`, the same harness
  the packet-1/2/3 claim tests already use) whose live issue state is
  genuinely `Done` (proven by a real post-merge hop walk, not asserted
  by fiat). Asserts: no exception, the durable return completes (review
  `qa_rejected`, queue `in_development`), the `qa-rejected` effect row
  is `completed` with `response["retired"] is True` naming both
  statuses, zero Linear writes. Then resets that same row to `pending`
  (the exact shape of the six known stale production records) and runs
  `reconcile_returned_projections("demo")` -- the literal method
  `resume_settlements` (and therefore `merger-turn`, `submit-review`,
  and `hermes merge-settle --project demo`) calls -- twice: the first
  pass retires it, the second is a no-op with zero additional Linear
  reads or writes.
* `test_a_legally_reachable_return_still_projects_normally` -- the same
  harness with `qa_origin="ryan_assigned"` so the merged issue's live
  status is `QA` (not `Done`): `reject_from_qa` still writes Linear
  normally and the effect completes WITHOUT `retired`, proving the new
  check does not change behavior for a resolvable transition.
* `test_a_workflow_refused_approval_retires_family_wide` -- drives
  `acceptance.service.record_verdict(admitted, "ENG-30", verdict)` (the
  real entry point `MergerTurnService`'s atomic rework settlement calls
  directly, and `complete_review` calls internally) with a fresh
  `approved` verdict against a REAL `LinearClient` (`_wire_done_linear`)
  whose live issue state is genuinely `Done`. Asserts the approval's
  `Review` projection retires with the identical `{"retired": true,
  "reason": ...}` marker the return family uses, zero Linear writes,
  and that a `reconcile_returned_projections` replay makes no additional
  Linear call. A companion block on a second, distinct issue (`ENG-31`,
  wired to `In Development` via `_claimed_transport`) proves an
  ordinarily-reachable approval (`In Development -> Review`) still
  projects normally and is never retired.

All three tests exercise the real `LinearClient` transition-legality
check (not a recording fake that never validates transitions), so the
`ValueError` and its message are the exact production shape, not a
simulated one.

## Verification of the "supported command" acceptance bullet

No new CLI command was added. `hermes merge-settle --project <key>`
(no `--review`) already calls `ReviewService.resume_settlements`, which
already calls `reconcile_returned_projections` unconditionally -- the
existing docstring on `resume_settlements` already named this "the one
command that clears it" before this ticket. With this fix, running that
existing command against a project carrying the six known stale records
retires each one (proven by
`test_a_workflow_refused_return_retires_instead_of_retrying_forever`'s
second half against an identically-shaped seeded row), and running it
again is harmless (proven in the same test).

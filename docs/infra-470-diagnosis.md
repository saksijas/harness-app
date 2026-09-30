# INFRA-470 diagnosis: acknowledged `ci_failure` corrections on Done issues

Method: `sqlite3 -readonly ~/.local/share/hermes-orchestrator/state.db
".backup <scratch>/state.db"` at 2026-09-23T03:29Z; every query below ran
against that copy. The live file was never opened for writing; no
reconcile, `ci-settle` or correction command was run against it.
The branch was merged with `origin/main` at `102b2686`, which includes
INFRA-454 (`1f78344f`).

## Counts

`lead_corrections` with `source = 'ci_failure'`: 13 `acknowledged`,
6 `resolved`, 0 `pending`.

Of the 13 acknowledged rows, **11 belong to an issue that is `done`**.
These are 11 rows on 10 issues, because 1ALL-3208 has two. The ticket
named 7 issues. The live count is larger: 1ALL-3005, 1ALL-2819, 1ALL-3534
and the second 1ALL-3208 row were not in it.

| correction | issue | escalated merge | ledger row | how the issue reached `done` | active reservation |
|---|---|---|---|---|---|
| 2115f51c | 1ALL-3005 | 908493df | corrected (successor db53e41a) | linear_reconcile 09-20T08:17 | 9875b8a2 (never submitted) |
| b049abb8 | 1ALL-2819 | 4fe00e92 | corrected (successor c9cebf2d) | linear_reconcile 09-20T08:17 | none |
| 265134eb | 1ALL-3208 | db53e41a | corrected (successor 0e8e19d8) | linear_reconcile 09-20T08:17 | a85f7eb5 (epoch 0; see below) |
| 0eff2cd2 | 1ALL-3208 | 0e8e19d8 | corrected (successor e038865b) | linear_reconcile 09-20T08:17 | none |
| 057405c5 | 1ALL-3316 | e038865b | corrected (successor 4f94a04d) | linear_reconcile 09-20T17:10 | none |
| 678dcc3c | 1ALL-3358 | 91cefa06 | corrected (successor a900cc05) | operator `issue.completed` 09-22T02:38 | 37261437 (never submitted) |
| 3d6a3850 | 1ALL-3359 | feaf5958 | corrected (successor dac8061b) | operator `issue.completed` 09-22T02:38 | none |
| e32000f0 | 1ALL-3360 | a900cc05 | corrected (successor 9601b1f8) | operator `issue.completed` 09-22T02:38 | 31a87a26 (never submitted) |
| 61408071 | 1ALL-3475 | 9601b1f8 | corrected (successor a7f91c6c) | operator `issue.completed` 09-22T04:50 | none |
| f400610d | 1ALL-3282 | a7f91c6c | corrected (successor e0904c91) | operator `issue.completed` 09-22T04:50 | none |
| cec90cba | 1ALL-3534 | 9d49796b | corrected (successor 076bbd2a) | operator `issue.completed` 09-22T16:57 | none |

The same durable shape holds for all 11 rows:

- The issue is `done`. The review is `qa_rejected` and carries the merge
  sha.
- Exactly one `review.ci_escalated` event names the correction's
  `(issue_id, reviewed_sha)`, and that event names exactly one merge sha.
- The ledger row for that merge is `corrected` with a
  `successful_successor` binding. So a newer integration head has
  superseded the failure, and **no row is `failed`**. None of these CI
  failures is still the latest result for the live head.
- The `ci_repair_wakes` row for the merge is `escalated`.
- There are no `ci_repair_custody` rows at all.
- The rework packet is `rejected` for 4 rows (3360, 3475, 3282, 3534).
  The other 7 rows have none.

The other 2 acknowledged rows, 1ALL-3538 (`45c6e672`) and 1ALL-3567
(`119430d4`), are on `in_development` issues. They are live INFRA-249
escalations, the Builder is still owed them, and they must stay
untouched.

The 1ALL-3208 row `265134eb` was retired once, by its replacement
candidate a85f7eb5. It was then set back to `acknowledged` by the event
`operator.ci_rework_authorization_reopened` at 09-20T03:17. That event
keeps the epoch-0 reservation event, so
`active_correction_reservation_in` still reports it as active.

## Which writer should have retired each row, and why none did

Four writers can take a `ci_failure` correction to `resolved`. Each was
checked against these 11 rows:

1. **`lead_outbox.retire_correction_in`** (the replacement candidate's wake
   registration). This writer needs a registered replacement candidate.
   None registered, except 3208's a85f7eb5, which was later reopened by
   the operator. The other three reservations (9875b8a2, 37261437,
   31a87a26) have no review row: the candidates were never submitted.
2. **`resolve_correction_by_recovery_in` with `ci_repair_recovered`**
   (INFRA-375). This runs only when a Sol custody corrective merges. There
   are no custody rows.
3. **`resolve_correction_by_recovery_in` with `ci_cancelled_reclassified`**
   (INFRA-446). This applies only to a packet that proves a cancelled-only
   workflow, and only while the issue is `in_development`. Of the 11,
   only 1ALL-3316 qualifies. It is refused `escalation_not_restorable` on
   every tick because its issue is `done`. This is the F2 finding in
   docs/infra-446-candidate-notes.md.
4. **The Done writers themselves.** This is the actual gap. Two writers
   moved these issues to `done`:
   - `QueueStore.transition*` → DONE (5 rows, via `linear_reconcile`
     "linear status Done").
   - `QueueStore.complete` (6 rows, via operator `issue.completed`).

   Both writers close the issue's claims and, since INFRA-313 slice C,
   retire its still-`planned` rework packets
   (`retire_rework_packets_for_issue_in`). Neither writer ever touches the
   `lead_corrections` row the packets came from. The Done write therefore
   settles the correction's work item but leaves the correction itself
   outstanding.

After the Done write, no writer selects these rows. The result:

- `status` keeps listing them.
- A resumed Builder would rework a tree that is already green.
- The three unsubmitted reservations can never be withdrawn by a
  candidate that no longer has an issue to submit against.

## How much INFRA-454 covers: none

INFRA-454 does not touch `lead_corrections` at all:

- `terminal_ownership.projection_drift_issues` selects only issues whose
  newest *merged* review is settled and whose issue is **not** `done`.
  All 11 issues are `done` and all 11 reviews are `qa_rejected`, so the
  selector returns none of them.
- `_pending_correction` (the finalizer's hold) reads only
  `state = 'pending'`. It does not read `acknowledged`, and it does not
  write.
- INFRA-454's diff (`git show 1f78344f --stat`) changes
  `graph_lifecycle._issue_bound_node_row` and
  `terminal_ownership._work_node_active`. Neither reads
  `lead_corrections`.

INFRA-454 also makes this class more frequent, as its own follow-up note
records:

1. Done now happens at merge.
2. An INFRA-249 post-merge CI escalation therefore usually reopens the
   issue from `done`. 1ALL-3534 and 1ALL-3538 did this today.
3. Every such escalation that is then closed by an operator or Linear
   Done lands in this class. 1ALL-3534 already has.

**The ticket is not moot.**

## Fix direction (smallest, inside the existing `ci-settle` pass)

The ticket's acceptance names `ci-settle`. The INFRA-446 escalation undo
already lives in `CiSettlementTick._reclassify_stopped_failures`, and the
daemon drives the same tick. So the fix adds one retirement step to that
existing pass. It adds no new command, table, state or daemon step. The
step derives everything from durable facts:

- **Candidate rows.** The correction is `ci_failure` in `pending` or
  `acknowledged`, and its issue is `done` in the same project.
- **Identity.** Exactly one `review.ci_escalated` event names the
  correction's `(issue_id, reviewed_sha)` and a single merge sha M. If no
  event does, or if more than one merge is named, the row is skipped with
  a typed code and zero writes.
- **CI guard.** The ledger row for M must exist and must not be `failed`.
  A `failed` row is still the latest verdict for the head, so the
  correction is kept (code `ci_failure_current`). This hold clears itself
  when a newer head supersedes the row, which is the ordinary
  `_supersede_failure_with_newer_head` step on the same tick.
- **Write, in one transaction.** First, release any still-active
  reservation through `release_correction_reservation_in`. Then resolve
  the correction through `resolve_correction_by_recovery_in` with
  `resolution_reason = 'issue_terminal'`, `corrective_merge_sha = M` and
  `custody_id = 'issue-terminal:M'`. This mirrors the INFRA-446 usage.
  That function already settles the rework packet and journals
  `lead_correction.resolved`.
- **Replay.** A resolved row is no longer a candidate, so a replay writes
  nothing.

The step runs before `_reclassify_stopped_failures`. As a result,
1ALL-3316 retires and stops being refused `escalation_not_restorable` on
every tick.

**Escalated wake: left `escalated` (deviation from the ticket body, by
evidence).** On the live database, the four ci_failure corrections that
the *ordinary* handoff resolved (1ALL-3355, 3434, 3032, 3469) all still
have `escalated` wakes. `escalated` is therefore already the normal end
state of a wake whose correction resolved.

Only two code paths read an `escalated` wake, and neither can act on
these rows:

- `ci_repair_custody.begin`, and only when the lineage settles at a
  `failed` ledger row. All 11 of these rows are `corrected`.
- INFRA-375's `mark_escalated_ci_repair_repaired_in`, and only on a
  custody corrective merge. The restore that this path composes requires
  an `in_development` issue, so on a `done` issue it refuses whether or
  not the wake is retired. Retiring the wake here
would add a second convention for one class, and nothing would read it.

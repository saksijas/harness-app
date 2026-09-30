# INFRA-472 diagnosis: a Sol-held lease at a rejected candidate

Evidence comes from a read-only `.backup` copy of the live state database
taken on 2026-09-22. No reconcile, withdraw or lease command was run against
live state.

## Custody transitions today

A worktree lease has one writer: `fable` (the Builder) or `sol` (the
Reviewer side). Every change goes through a compare-and-set on
`(lease_id, writer_role, writer_generation)` and bumps the generation.

| Transition | Where | Wake write in the same transaction |
|---|---|---|
| fable -> sol at submit | `CandidateEmitter` via `WorktreeLeases.transfer_writer_in` | wake registered |
| sol -> fable on `corrections_required` | `ReviewService._return_writer_to_fable_in` (atomic rework settlement) | wake `completed` |
| sol -> fable on merge | `_return_merged_writer_to_fable_in`, repaired by `reconcile_merged_leases` in `resume_settlements` | n/a |
| sol -> fable on a descendant submit | `cli._candidate_submit_recover_descendant` | ancestor wake `completed` |
| sol -> fable on withdrawal of a pending wake | `CandidateWithdrawal` (`_terminalize_wake` + `_transfer_lease_to_fable`) | wake `rejected` |
| sol -> fable before registration (INFRA-358 "Sol custody return") | `withdraw_unregistered_reservation`, actor `candidate_withdrawal.reservation` | no wake exists |
| stranded corrections return | `rework-lease-reconcile` (`reconcile_rework_lease`) | none |

Only one code path writes `wake_deliveries.state = 'rejected'`:
`CandidateWithdrawal._terminalize_wake`. It moves the lease back to `fable`
in the same transaction. `CodexMerger.release_delivered_wake` also accepts
`outcome="rejected"`, but its only caller passes `deferred`. When the code
rejects a wake, the lease always comes back to the Builder in the same step.

## What happened to INFRA-382

Lease `ad5800f7c4d74f6881c6f07016187fd1`. Here is its journal
(`worktree.writer_transferred`) next to the wake rows:

| When (UTC) | Gen | Writer | Candidate | Wake |
|---|---|---|---|---|
| 09-18 18:44 | 2 | fable -> sol | 58b551d2 | completed (corrections) |
| 09-18 18:53 | 3 | sol -> fable | 58b551d2 | |
| 09-18 19:46 | 4 | fable -> sol | 59bbf596 | completed (corrections) |
| 09-18 19:55 | 5 | sol -> fable | 59bbf596 | |
| 09-18 20:39 | 6 | fable -> sol | 32ef3224 | pending, queued behind the one open PR |
| 09-20 20:51:34 | - | (none) | 32ef3224 | `rejected`, attempts 6, **no event** |
| before 09-22 14:26 | 7 | sol -> fable | | **no event** |
| 09-22 14:26 | 8 | fable -> sol | 05b283bd | completed (corrections) |
| 09-22 17:19 | 10 | fable -> sol | e9c0439c | merged |

The wake for 32ef3224 was never delivered. It has no `thread_id`,
`generation` or `admission_kind`. Its only events are five
`merger.admission_catchup` rows (`publication_pending:open_pull_request_occupied`,
09-20 20:04 to 20:10). Its `updated_at` is `2026-09-20T20:51:34.000000+00:00`.
The service never writes that format: every stamp comes from
`datetime.isoformat()`, which leaves out a zero microsecond field, and no
source file uses `%f`. There is no `wake_delivery.withdrawn` receipt for it
either. The other four `rejected` wakes in the database all have
`attempts = 0` and a withdrawal receipt; this one has `attempts = 6` and
none. So an operator (during the 09-20 wind-down) rejected the wake by hand
with SQL and left the lease `sol` at 32ef3224. Generation 7 is the
Coordinator's later hand-back, also with no journal event.

**Premise correction.** The issue says the wake was "REJECTED at intake".
No intake or Merger code path did that. The rejection was a hand edit. The
stranded state is real, and a hand edit or a future code path can produce
it again. Right now nothing agent-runnable clears it.

The operator most likely edited by hand because the supported route,
`candidate-withdraw` on the pending wake, refused `wake_attempted`. The
queue wait had pushed `attempts` to 6. INFRA-431 (c3fc9968, merged
2026-09-22) stops counting queue waits as attempts, so on today's runtime
that route would have worked. After the hand rejection, every command
refused:

* `candidate submit` (descendant 05b283bd): `_candidate_submit_recover_descendant`
  counts wakes for the Sol-owned sha in `pending/delivered/admitted/stalled/
  publication_refused/deferred`. A `rejected` wake is not in that list, so
  the count is 0 and it refuses "expected one outstanding wake".
* `rework-lease-reconcile`: it starts from the newest `corrections_required`
  review (59bbf596) and requires the lease to be `sol` at that sha. The
  lease is at 32ef3224, so it refuses "not sol-owned at the reviewed sha".
* `candidate-withdraw`: the wake is no longer `pending`, so it refuses
  `wake_not_pending`.
* `relinquish_worktree_writer`: covers Fable-held leases only.

## INFRA-358 and INFRA-454

INFRA-358's "Sol custody return" covers a correction reservation that
reserved and moved the lease but never registered a wake. It proves
custody through the *absence* of a wake. Here a wake existed and was
terminal, so that path does not apply, by design. The pending-wake
withdrawal it sits beside needs `state = 'pending' AND attempts = 0`, and
this wake failed both conditions.

INFRA-454 (1f78344f) changes only `graph_lifecycle.py` and
`terminal_ownership.py`: an issue's own graph node and its terminal
ownership. It does not touch `worktree_leases`, `writer_role` or
`lease_transfer`. It does not affect this state.

## Live distribution now

8 active leases are `sol`. All sit at a `pending` or `delivered` wake. No
live lease is currently stranded at a `rejected` wake.

## Fix (smallest)

Add one predicate, "Sol-held lease at a rejected candidate". It holds when:
the lease is active and `sol`; its `submitted_candidate_sha` has at least
one wake row, and every such row is `rejected`; the issue has no
outstanding wake; and there is no unsettled `submitted` verdict for that
sha. Custody returns through the ordinary `transfer_writer_in` CAS
(`worktree.writer_transferred`, one event) and clears the rejected sha.
This matches the withdrawal path, so the lease looks like any fresh
Builder lease and shape 1 of the unregistered withdrawal stays available.

* The existing reconcile pass (`resume_settlements`, next to
  `reconcile_merged_leases`) applies it automatically at startup, at
  intake boundaries and on `merge-settle`.
* `rework-lease-reconcile --project P --issue I` applies it first, so an
  agent can also clear the state by hand. Once the lease is returned, the
  same command answers `already_returned`.
* `candidate submit`'s refusal for this shape names `rework-lease-reconcile`.

A lease whose wake is pending, delivered, admitted or otherwise
outstanding still refuses.

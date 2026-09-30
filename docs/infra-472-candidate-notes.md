# INFRA-472 candidate notes

Diagnosis: `docs/infra-472-diagnosis.md`.

## Failed transition

On 2026-09-20 an operator rejected INFRA-382's queued wake for 32ef3224 by
hand with SQL. No event was written, and `updated_at` carries a
`.000000` stamp that no code writes. The lease stayed `sol` at 32ef3224.
The code has exactly one `rejected` writer, candidate withdrawal, and it
returns the lease in the same transaction. That route refused because
queue waits had pushed `attempts` to 6; INFRA-431 has since fixed that.
After the hand rejection, every agent command refused this shape.
INFRA-358's Sol custody return covers only a reservation that never
registered a wake. INFRA-454 does not touch lease custody.

## Change

`ReviewService` (`src/hermes_orchestrator/reviews.py`):

* `_rejected_candidate_lease_in` is the predicate. It holds when there is
  exactly one live lease for the issue; that lease is `sol` at a recorded
  sha; every wake for that sha is `rejected` (at least one); the issue has
  no wake outside `completed`/`rejected` (`wake_deliveries.state` has no
  `superseded` value -- that belongs to `reviews.state`, a different
  table; an earlier draft of this predicate named it by mistake); and no
  verdict for the sha is still `submitted`.
* `return_rejected_candidate_lease` is the one supported path. It
  re-proves the predicate inside its own transaction, then returns the
  writer through `WorktreeLeases.transfer_writer_in`, which writes one
  `worktree.writer_transferred` event. It clears the rejected sha,
  matching the withdrawal path, so the lease has the fresh-Builder shape
  and later withdrawal shapes still apply.
* `reconcile_rejected_leases` runs in `resume_settlements` right after
  `reconcile_merged_leases`. That covers startup, intake boundaries and
  `merge-settle --project`, so no operator step is needed.
* `reconcile_rework_lease` (the `rework-lease-reconcile` CLI) tries this
  path first. Replay answers `already_returned` when the lease is `fable`
  with no recorded sha and the issue's newest wake is `rejected`.
  Otherwise the corrections path runs unchanged. A `CleanupBlocked` from
  the CAS is reported as a refusal, not a traceback.

`cli._candidate_submit_recover_descendant`: when the Sol-owned sha has no
outstanding wake but does have a rejected one, the refusal is
`ancestor_rejected`. It names the clearing command, rendered through
`command_names.render`.

Unchanged: a Sol-held lease whose wake is pending, delivered or admitted,
or that has an outstanding successor wake, still refuses with the
existing message and zero writes.

## Existing-mechanism search (review contract section 5)

Searched for a clearing/transfer shape already proven in the codebase
before adding anything: `candidate-withdraw` (`CandidateWithdrawal`,
`candidate_withdrawal.py`), `rework-lease-reconcile`
(`ReviewService.reconcile_rework_lease`), `relinquish_worktree_writer`,
and INFRA-358's unregistered-reservation return
(`WorktreeLeases.withdraw_unregistered_reservation`). All four move a
lease `sol -> fable` through the same underlying CAS,
`WorktreeLeases.transfer_writer_in`, each proving a different durable
shape first. The diagnosis (`docs/infra-472-diagnosis.md`) shows none of
the four proves this shape: withdrawal requires `state = 'pending' AND
attempts = 0`; `rework-lease-reconcile` requires the lease's recorded sha
to equal the newest `corrections_required` review's `reviewed_sha`;
INFRA-358 requires no wake to exist at all; `relinquish_worktree_writer`
is fable-only. Per the issue's own boundary, this candidate extends
`rework-lease-reconcile` and the existing `resume_settlements` reconcile
pass (next to `reconcile_merged_leases`) rather than adding a new CLI
command, a new table, or a new poll loop -- the same `transfer_writer_in`
CAS, the same `worktree.writer_transferred` event shape, and the same
try/except-and-continue reconcile-loop shape `reconcile_merged_leases`
already uses. `_rejected_candidate_lease_in` and
`_returned_from_rejected_candidate` also reuse
`ReviewService._resolve_live_lease` (the "exactly one live lease for this
issue" proof every other rework path in this class uses) instead of a
second copy of that query.

Corrected from the original draft: `_TERMINAL_WAKE_STATES_SQL` named
`superseded` as a third terminal `wake_deliveries.state`. That value is
never written to that table anywhere in the codebase (it is a
`reviews.state`/`runtime_activations.state` value); the draft's author
conflated the two tables. Removed -- the only two real terminal states
are `completed` and `rejected`. This was a latent no-op (no row is ever
`state = 'superseded'`, so the extra literal never changed which rows
counted as outstanding), not a live bug, but it was wrong and would have
misled the next reader.

## Tests

`tests/test_rejected_candidate_lease.py`: 5 test functions (7 collected
cases -- one is parametrized pending/delivered/admitted) on the live
INFRA-382 shape. That shape is a real git lane; a lease handed to Sol at
candidate C; C's only wake `rejected`; and the issue's newest
`corrections_required` review at an older sha P with a settled verdict.
Every case runs through the real CLI entry point (`candidate submit`,
`rework-lease-reconcile`, or `merge-settle`), per the review contract.

* The submit refusal names the command. `rework-lease-reconcile` returns
  the lease (one journal event, generation +1, sha cleared). Replay is
  `already_returned` with a byte-identical snapshot. `candidate submit`
  then succeeds.
* A pending, delivered or admitted wake is still refused, with zero writes
  (parametrized, 3 cases).
* A rejected wake with an outstanding successor wake is refused, with
  zero writes.
* `merge-settle --project demo` (the resume pass) returns the lease, and a
  second run writes nothing.

Verified: `uv run pytest tests/test_rejected_candidate_lease.py -q` ->
7 passed. Also ran, unchanged and passing: `tests/test_cli.py -k
"rework_lease_reconcile or candidate_submit_recover_descendant or
merge_settle"` (6 passed), `tests/test_candidate_submit_descendant.py`
and `tests/test_worktree_writer_transfer.py` together (32 passed), and
`tests/test_merger_turns.py` (221 passed, 1 pre-existing failure --
`test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`,
confirmed by re-running it against the unmodified `cli.py`/`reviews.py`
at this branch's parent commit, where it fails identically; unrelated to
this change, which touches neither thread loading nor RPC session
state). `uv run ruff check` on all three changed/added `.py` files is
clean.

Competing mutation on the CAS itself (two connections racing
`transfer_writer_in`) is not re-tested here: it is the same CAS
`test_worktree_writer_transfer.py` already exercises, and no existing
`rework-lease-reconcile` test races it either -- this command is a
single-process CLI invocation, and the race belongs to the shared
primitive, not to this predicate.

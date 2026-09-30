# INFRA-328: recover already-failed zero-custody launches without retry amplification

## Production failure

The `harness-runtime-environments` canary INFRA-323 is `in_development`, but
its active development work claim and its never-acknowledged published
assignment stay bound to the original project cell, which failed before
confirmation when its profile became Fable-capped. That seat never acquired
custody: no acknowledged assignment, child, packet, Candidate, Review, or
implementation output.

The recovery sweep (`ProjectCellService._recover_one`) runs whenever the
project has no active development cell, `_pick_issue` selects the issue with
the newest active claim, and `dispatch` creates a fresh cell, a generation-1
worker binding and a profile lease. The activation transaction then finds the
issue's existing complete `published` packet bound to the OLD cell and
session, cannot supersede it under the new session (the CAS requires the
packet's own session), and refuses. The start fails through
`_fail_unconfirmed_start`: the cell becomes `failed`, the lease is released
and the cmux seat closed, but the fresh worker binding was never retired and
nothing stopped the next sweep. At diagnosis: 364 failed cells, 364 active
bindings attached to failed cells, 365 closed surfaces, one iteration about
every 35 seconds. The INFRA-302 `failed-launch-reseat` refused the original
cell with `IDENTITY_DRIFT:cell` because it authorized only a live incumbent.

## Repair, in the existing lifecycle

1. **Reseat accepts an already-failed incumbent (items 1 and 2).**
   `failed_launch_reseat._prove_authorized` admits an incumbent cell in state
   `failed` only when: the cell carries a durable `project_cell.start_failed`
   event; the issue's exactly-one live assignment is bound to that cell and
   session and is still `published`; that assignment's claim is the issue's
   active development claim on that cell and its lease is a live fable lease;
   there is zero custody (children, packets, Candidates, Reviews, wakes) and
   zero process custody (no active lead seat on the cell, no launch whose
   session still holds an active channel registration); the incumbent binding
   is active or already retired, and no other session holds an active binding
   on the cell; the incumbent profile is durably capped or the start failed
   under `subscription_limit`; and the replacement is the unique eligible
   unleased alias. For a failed incumbent the identity proof is STRICT (Sol
   correction 0b2b8c29 C04): the predecessor packet must name a non-null
   claim and lease that are the issue's active claim on this cell and a live
   fable lease, its profile must be the cell's, its seat generation must be
   recorded and equal the proven binding generation (a missing generation is
   a refusal for a package-managed service, never inferred from the selected
   binding, the successor's recomposed packet, or the packet's own
   publication history; an ordinary non-package-managed cell's packet never
   carries a generation and keeps its existing behavior; Sol correction
   a7fdf5ae), and its package hash must
   equal the seat package bound at that generation (a package-managed
   service refuses a null package); those identities are retained on the staged row and
   re-proven before every seat retry and first inside the transfer
   transaction, so drift refuses with the incumbent and predecessor
   untouched. Live incumbents keep their existing, deliberately more lenient
   packet compatibility. The transfer reuses `transfer_failed_launch_in`: the seat
   staged for a cell with no active incumbent seat is already active, the
   ownership move binds the next generation when the incumbent binding is
   retired, the cell returns to `active`, and the successor assignment
   carries the same claim, lease, issue, and instruction. The predecessor
   assignment is superseded; no duplicate logical owner exists. There is no
   incumbent process to retire, so completion follows the replacement's
   authenticated acknowledgement.
2. **Retry suppression (item 3).** Before creating any cell for an
   `in_development` issue whose active development claim belongs to a
   `failed` cell, `dispatch` returns the stable status
   `failed_launch_recovery_pending` naming the failed cell and the recovery
   route, journals `issue.failed_launch_recovery_pending` once per
   (issue, claim, cell), and the sweep no longer selects that issue. Nothing
   is created. Ordinary dispatch resumes on its own once the claim's cell is
   reseated to `active` or the claim is closed.
3. **Failed pre-confirmation launches leave no active binding (item 4).**
   `_fail_unconfirmed_start` retires the failed cell's worker binding in the
   same transaction that marks the cell `failed`
   (`WorkerBindings.retire_in`, journaled `worker_binding.retired`), keeps
   closing the cmux seat, and closes only the failed session's own channel
   registration through its owner (`ChannelHub.close_session_registrations`,
   called with its keyword `reason`; a composition-level test drives the
   real hub, C01).
4. **Residue reconciler (item 5).** `failed-launch-residue-reconcile
   --project <key> [--limit N] [--cell <id> ...] [--json]` runs
   `failed_launch_residue.reconcile_failed_launch_residue`: discovery only
   lists candidate cells; every proof runs inside the same immediate
   transaction as the retirement (C02, C03): the cell is still this
   project's and still `failed`, its `start_failed` event names the same
   failed session (the proven failed incarnation), the active binding to
   retire belongs to THAT session (a successor's binding after a reseat is
   never touched; the cell is skipped), no acknowledged assignment exists on
   ANY of the cell's claims, no started child exists in the failed session,
   no nonterminal delegation packet exists anywhere on the cell regardless of
   session (the same cell-wide reservation fence `lane_intent` and the reseat
   use; Sol correction a7fdf5ae), no Candidate, Review or wake exists for
   those issues, and no live process evidence
   exists (a launch whose session still holds an active registration, or an
   active or residual lead surface) -- live or ambiguous process evidence
   reports `blocked` without stripping authority. Only then is the binding
   retired by a CAS fenced to the proven failed session. A cell that does
   not belong to this defect is `skipped`. Active cells, other projects, PR2, worktrees and the filesystem
   are never touched, and no registration or surface is ever closed here
   (item 6: channel registration proof stays with its owner). A rerun finds
   nothing active and reports every cell already converged with zero writes.

## Live state at candidate time (read-only, 2026-09-14 ~03:50 UTC)

The loop stopped at 03:43 UTC: no `harness-runtime-environments` cell has
been created since, the 364 historical failed cells carry no active worker
binding any more (retired by the coordinator's cleanup), and the original
cell 9aee264e is now bound to a fresh session with `max-b` leased to the
project -- the rotate-lead recovery through INFRA-302's in-place permit
correction landed. Against a fresh logical clone of that ledger the
reconciler reports all 364 failed cells `already_converged` with zero writes
on two consecutive runs and leaves the three active cells and the other
projects untouched; the reseat's authorization probe refuses the original
(now stale) incumbent session with `SESSION_MISMATCH`, which is the correct
answer once the cell has a live owner. The repair therefore closes the class
of defect for the next occurrence rather than performing the live recovery
itself.

## Live recovery order (Sol/operator-owned after activation), for a recurrence

1. Activate the merged runtime; the sweep stops creating cells immediately
   (`failed_launch_recovery_pending`).
2. `failed-launch-residue-reconcile --project harness-runtime-environments`
   converges the 364 historical bindings; the surfaces and registrations are
   already closed, so every cell should report converged.
3. `failed-launch-reseat --cell 9aee264e-4834-417b-a2bc-fd2964b6116c
   --session ae0ff1bf-6e7c-4e83-8f15-f7312e41d4f7` stages the replacement on
   the unique eligible unleased profile, transfers ownership and publishes
   the INFRA-323 successor; the replacement's authenticated acknowledgement
   completes it.
4. Proof: one stable acknowledged Runtime Builder, exactly one ready Runtime
   Merger, no new failed cell or cmux close for two retry intervals, and the
   residue converged without raw SQLite edits or forced filesystem removal.

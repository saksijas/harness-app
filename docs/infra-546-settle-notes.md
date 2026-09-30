# INFRA-546 notes

## settle

`settle <issue_id> --evidence <text> [--decided-by <name>] [--dry-run]
[--json]` is the one-step version of the `completion-dispose` /
`queue-complete` sequence an operator otherwise runs by hand:
`queue-complete` refused with `scope_required` -> find the residual with
`explain`/`stuck` -> `completion-dispose --disposition obsolete
--evidence ...` -> `queue-complete` again. `settle` composes the same two
primitives in one command and adds nothing new underneath them. The
project is the issue's own admitted project (`queue.get(issue_id)`), as
in `queue-complete`; there is no `--project` flag.

### Entry point

`cli._settle` (`src/hermes_orchestrator/cli.py`), dispatched from the
`settle` subcommand parser, the same `if args.command == "..."` block
`queue-complete` and `completion-dispose` use. It is CLI-only: neither
command it composes is a `hermes-command` intent.

`_settle` reuses, and does not reimplement:

- `residual_completion.observe_residuals` -- the residual reader
  `explain`, `stuck`, `queue-complete` and `completion-dispose` share;
- `cli._open_completion_barrier` -- the barrier `queue-complete` and
  `completion-dispose` open;
- `CompletionBarrier.dispose_in` -- the write `completion-dispose
  --disposition obsolete` performs;
- `QueueService.complete` -- the write `queue-complete` performs.

### What settle will and will not dispose

`settle` obsoletes only stale bookkeeping. A blocking residual that is
live work (`cli._SETTLE_LIVE_STATES`) refuses `residual_not_disposable`
with zero writes:

| kind | live states |
| --- | --- |
| `review` | any (a Merger decides it) |
| `child` | `started`, `ambiguous` |
| `packet` | `reserved` |
| `claim` | `active` |
| `assignment` | `published`, `acknowledged` |
| `handoff` | `submitted` |

What remains disposable is an unfinished `work_node` (`planned`,
`running`, `blocked`) and a `returned` packet nobody accepted. There is
no override flag: `completion-dispose` stays the explicit,
per-decision path for anything else.

### State change and side effects

Two transactions, in order:

1. **Observe, check, dispose** -- one `database.transaction()`
   (`BEGIN IMMEDIATE`). `observe_residuals` on the write connection; any
   live residual refuses (the transaction rolls back, nothing written);
   if anything blocks, `CompletionBarrier.dispose_in` on the same
   connection writes one `ResidualDispositionStore` row with
   `decision.kind = "obsolete"`, `decided_by = --decided-by` (default
   `"operator"`), `evidence = {"note": --evidence}` -- the row shape
   `completion-dispose --disposition obsolete` writes. Nothing blocking:
   no row.
2. **Complete** -- `QueueService.complete(issue_id, reason="settle
   <issue_id>", evidence=<--evidence>)`, the call `queue-complete` makes
   (it CASes the issue to `DONE` and runs `settle_terminal_issue_in` in
   the same transaction).

`--dry-run` is a read-only `observe_residuals` and returns.

### Identity and revision checks

- **Which residuals were disposed.** `ResidualDispositionStore.apply_in`
  binds the disposition to the exact blocking set observed on the write
  connection (`covered_residuals` / `inventory_fingerprint`), unchanged
  from `completion-dispose`.
- **Idempotency key.** `settle:<issue_id>:obsolete:<digest>`, where the
  digest covers `{"evidence", "decided_by", "inventory"}` and
  `inventory` is the store's own fingerprint
  (`_digest(_canonical_residuals(blocking))`). The same evidence over
  the same inventory replays the existing row; while the issue is still
  open, a changed inventory (a new residual appeared after an earlier,
  uncompleted settle) is a new key and so a new disposition covering
  the new set, never a stale replay of the old one. Once the issue is
  done, no key is derived at all (see "Replay after completion").

### Retry and recovery

- **Crash between dispose and complete.** The disposition is durable;
  the issue is still open. Re-running `settle` with the same evidence
  observes the same inventory, derives the same key, `apply_in` replays
  the existing row, and `settle` proceeds to `queue.complete`.
- **Replay after completion.** The dispose transaction first re-reads
  `admitted_issues` on its own connection; an issue already `DONE`
  returns its current row with `disposed: []` and writes nothing -- no
  disposition, no `residual_disposition.applied` event, no completion --
  whatever `--evidence`/`--decided-by` the replay carries and whatever
  residual appeared since (correction db8ffa36 packet 5).
- **Unknown issue.** Refuses `settle_unknown_issue` (a registered code,
  `{"refused", "issue_id", "refusal"}` under `--json`) and writes
  nothing.

### Competing mutation

The live check and `dispose_in`'s own re-observation run on the same
connection inside one immediate transaction, so a residual that appears
between a caller's earlier read (e.g. `--dry-run`) and the write is
either seen and refused (live) or covered and recorded (stale) -- never
obsoleted unseen. `queue.complete`'s own `ScopeRequired` and
`ReviewCustodyActive`, raised in transaction 2, are reported with the
`queue-complete` payload shape plus a `"disposed"` key naming what
transaction 1 disposed.

### Refusal behavior

| Refusal | When | Writes |
| --- | --- | --- |
| `residual_not_disposable` | a blocking residual is live work (table above) | zero |
| `scope_required` (via `ScopeRequired`) | `queue.complete` still finds a blocking residual after disposal | none beyond transaction 1 |
| (`ReviewCustodyActive`'s own reason) | the issue's candidate is in exact review custody | none beyond transaction 1 |

`residual_not_disposable` is registered in
`src/hermes_orchestrator/refusals.py`, its `clear` pointing at running
`completion-dispose` by hand.

## settle --superseded-by (INFRA-570)

`settle <issue_id> --superseded-by <issue_id> --evidence <text>` settles
an issue that was folded into or superseded by another, even while its
project has an active project cell. Without it, `queue.complete` keeps
the active-cell guard for a queued issue and now refuses with the typed
`issue_in_active_cell`, whose clear names this command
(`queue-complete` and `completion-dispose ... obsolete` both report it).

### Existing mechanism searched: `reconcile --linear`

`LinearQueueReconciler.run` (`linear_reconcile.py`) already moves a
non-terminal issue to done, with no active-cell guard, when Linear reads
Done, Canceled or Duplicate (`queue._LINEAR_TERMINAL_STATUSES`), through
`transition_if` -> `_apply_transition`'s DONE branch. Why it did not
settle INFRA-379 (read-only check of the live db, 2026-09-25):

- its only composition is the operator command `reconcile --linear`
  (`cli.py`); no daemon tick or service composes it;
- it last ran 2026-09-20T17:10Z (27 `issue.reconciled_from_linear`
  events, none since), before INFRA-379 was folded into INFRA-560 and
  cancelled in Linear (the `completion-dispose ... obsolete` attempt is
  2026-09-25T14:08Z).

So `reconcile --linear --project agent-orchestration` run today would
settle INFRA-379. The flag is still kept because it settles from harness
evidence alone -- no Linear round-trip, no dependence on someone having
cancelled the Linear issue first, no bounded read pass over every other
issue of the project -- and records `superseded_by` on `issue.completed`
as the audit trail of the fold.

### The check

The flag skips ONLY the active-cell guard. That guard protects a queued
issue the cell may be dispatching; dispatch compare-and-sets
`queued -> in_development` in the same transaction that opens the claim
and the assignment (`cells.py`), so reading `queued` inside
`QueueService.complete`'s immediate transaction already proves no
dispatch owns it. Live work an issue does hold (a claim, an assignment,
a reserved packet) stays a blocking residual that settle refuses as
`residual_not_disposable`, flag or not.

| Refusal | When | Writes |
| --- | --- | --- |
| `superseded_by_invalid` | the superseding issue is unknown, in another project, or the issue itself | zero |

`queue.supersession_refusal_in` makes that identity check in
`QueueService.complete`'s own transaction, and settle also makes it in
its dispose transaction before any disposition, so the refusal writes
nothing even when a disposable residual would otherwise be obsoleted.
The superseding issue need not be done: a cancelled absorber arrives as
done anyway, and an issue may be folded into one still in progress.

In the same transaction as the Done write, the completion journals
`issue.completed` carrying `superseded_by` and runs the INFRA-531
terminal settle that closes the issue's node. A replay finds the issue
done and writes nothing.

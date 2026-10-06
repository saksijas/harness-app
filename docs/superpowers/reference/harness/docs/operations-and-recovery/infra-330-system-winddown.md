# INFRA-330: durable system wind-down and explicit resume

## Outcome

The user can deliberately turn Harness off and back on, preserving
unfinished work for later resumption. Off is a resumable operational
state, not cancellation or completion. This change records the
capability and proves it on composed runtime paths; it is not an
instruction to power the host off.

## The one durable record

Migration 0100 adds `system_operating_state`, a single row (no row means
on) with an `intent` (`on` or `off`) and a `phase`:

| Phase | Meaning |
| --- | --- |
| `on` | normal operation |
| `winding_down` | intent off is recorded; admissions are closed; active work is reaching bounded safe checkpoints |
| `off` | safely off: the remaining-work inventory is empty, nothing managed executes, nothing can automatically restart |
| `blocked` | intent off, but remaining work or an unconfirmed process stop prevents an honest safely-off |
| `resuming` | intent on is recorded; actual processes and in-flight external effects are being reconciled before admission reopens |

The intent is persisted before anything stops. A timeout or a missing
receipt is never reported as safely off; only an empty inventory earns
that phase.

## What honors it

`system_winddown.execution_allowed` is the one predicate every automatic
start or restart path consults:

| Path | Behaviour while not on |
| --- | --- |
| scheduler plan | plans an `admission_blocked` action naming the system hold |
| issue dispatch and its transaction-local capacity guard | refuses |
| Stop-hook idle dispatcher, daemon `work_ready` replenish wake, `continue_work` | compose or commit nothing |
| continuation admission (wakes, child receipts, assignments) | held with the system hold reason |
| failed-launch reseat, stalled-lead restart, rotation and takeover, channel restore and reconnect, hook relaunch, dead-lead respawn | refuse to launch or respawn |
| daemon startup | starts inspection-only: hub, status, work-context, and reconciliation stay available, no supervisor dispatch, no seat launch, no reviewer App Server open |
| reviewer startup and candidate release | `MergerSession.startup` runs its execution-capable recovery (open, resume settlements, recover outstanding) only when allowed, otherwise journals `system.inspection_only` for the merger component and defers. The authoritative admission fence is `CodexMerger.register_wake`, the one boundary every direct or queued reviewer delivery passes through: it reads the durable hold on its own write connection, by default and with no wiring, immediately before the claim that admits delivery. A wake's durable `pending` row is still registered so nothing is lost, but it is never claimed while held; one `merger.release_held_system` event is journaled per wake and `MergerTurnService.release_next_candidate` reports `system_held` |

launchd's KeepAlive and a runtime-activation kickstart restart the daemon
process, but the daemon reads the durable record and comes back
inspection-only, so automatic relaunch never undoes an intentional off
state. Monitor wakeups are admitted through the same predicate and are
held.

## Wind-down

`request_wind_down` writes the off intent with phase `winding_down`.
Each `advance_wind_down` pass expires dead process leases using the process
registry’s identity checks, then recomputes the exact remaining work from
the existing journals and custody records, never rewriting them:

| Kind | Source |
| --- | --- |
| child | `lead_children` rows still started on a live seat |
| process | owned `process_leases` active or stopping |
| worktree | an active lease whose seat has no current `checkpoint_safety` evidence: the row must be `safe` and bound to the exact cell and session, the same predicate `CheckpointSafetyStore.current` uses; missing, invalidated, or stale-session evidence all remain work |
| review | a review awaiting a verdict; `corrections_required` is preserved |
| correction | pending corrections are saved for resume and do not block off |
| settlement | a merge settlement still merging |
| external_effect | a pending effect other than a Linear status projection |
| activation | an unresolved activation; refused applies are terminal, ambiguous applies block |

Native agents' existing `lead_turn.stopped` receipts now produce
`checkpoint_safety` evidence automatically during wind-down. The proof
must match the current active cell/session, have no started children,
and be newer than managed work delivery, every native prompt/lifecycle
event, and the current cell’s latest update. A session rotating away and
back cannot reuse its old Stop; non-binding cell updates also conservatively
require a fresh Stop. An
invalidated checkpoint cannot be restored using an older Stop. A newer
prompt, child start, or changed binding makes native evidence unusable.
The proof and checkpoint write share the inventory transaction.

An already-idle agent can be checkpointed on the initial wind-down pass.
Otherwise the native Stop hook advances wind-down after recording its
receipt; the last child completion does the same. These CLI hooks work
with the daemon stopped. No agent is launched to obtain a checkpoint,
no review is completed, and no commit or publication is forced: files
saved on disk and existing claims, branches, reviews and next-action
records remain available for explicit resume.

While unsafe work remains, the receipt names its exact leases. In-flight
operations still block; only an empty execution inventory settles off.

`force_stop` is a separate explicit path. It stops every owned active
process lease through the process registry's ordered stop and records
each outcome: `terminated` and `killed` are stops; `kill_unconfirmed` is
an uncertain effect that keeps the phase `blocked`. It never fabricates
checkpoint success or completion.

Force stop is a claimed operation bound to a durable version. Migration
0101 adds `version` to the single row; every write increments it. The
first transaction requires the off intent and records a
`force_stop_operation` claim (operation id, actor, claimed time, owner
pid, bound version) in the receipt, refusing while another claim is
owned by a live process. Before every destructive stop and again inside
the final receipt commit, the row is re-read and the intent must still
be off and the claim still ours; otherwise no further stop is issued,
`system.force_stop_superseded` names what was and was not stopped, and
the newer state is left untouched. `request_resume` refuses while a
live-owned force-stop claim exists. A claim is released only when its
owner process is proven dead; elapsed time alone never releases it, and
a claim with no recorded owner is honoured. Each off, on, off generation
mints a new operation id and a higher version, so an older operation's
write can never match.

## Startup while off

The daemon opens the runtime, journals `system.inspection_only`, and
runs without dispatch: status, work-context, reconciliation, and the
channel hub stay available so the operator can inspect without
resuming. Preserved state stays exactly as it was: dirty work on its
checkpointed branch, pending Candidates and reviews, correction state,
claims and leases, the current intent revision from INFRA-327, and the
next legal action.

## Explicit resume

`request_resume` writes the on intent with phase `resuming`.
`complete_resume` expires dead process leases, lists any orphan, lists
any pending non-projection external effect, and settles the row `on` only when both
lists are empty. It writes nothing to issue pauses, cancellations,
claims, leases, candidates, reviews, or the intent revision, so
unfinished work continues under the latest user intent with no
duplicate agents, repeated merges or publications, or replay of
completed work.

## Resume takes effect without a daemon restart

Dispatch and the maintenance ticks (workspace tick, lead intake tick,
development-seat recovery) re-read the operating state on every call, so
once `system-resume` settles the row `on`, a daemon that started
inspection-only resumes dispatch on its next tick. The same tick calls
`MergerSession.reopen_if_allowed`, which runs the deferred reviewer
recovery exactly once, so pending candidate delivery resumes without a
daemon restart and is never duplicated. Only the one-time
startup steps (the cmux reconciler pass, the orchestrator workspace
start, the first intake tick) wait for the daemon's own next start; the
resume command says so in its output.

Linear `project` effects are saved unchanged across off and resume. They
are status projections, not execution authority, and follow the existing
reconciler’s nonblocking policy. They are neither marked completed nor
replayed by these commands. Other pending external effects still block.

A historical `restarted` or `ambiguous` activation is quiescent only when
its target is superseded, a later activation is verified and active, and
a daemon-start event proves that successor’s exact generation, checkout
and binary after both apply attempts began. Missing or mismatched evidence blocks;
the activation history is never rewritten.

## Idempotency and interruption

Every transition is a compare-and-set on the single row inside one
transaction, journaled under `system.*` events. Repeating a request
advances the same state machine. Machine loss mid-transition retains the
intended intent, and the next daemon start or command exposes the
unresolved evidence.

## Operator surface

```
hermes-orchestrator system-wind-down --reason "<why>" [--force] --json
hermes-orchestrator system-status --json
hermes-orchestrator system-resume --reason "<why>" --json
```

`status --json` and `work-context` carry the same state under `system`.

## Acceptance evidence

Composed runtime tests cover: wind-down during implementation with dirty
files and children, pending review and corrections, and an in-flight
merge or activation; a truthful safely-off receipt only when the
inventory empties; daemon restart while off stays inspection-only;
explicit resume reconciles and reopens; repeated off and on cycles;
crash at each transition boundary; newer human instructions and
persistent pauses win; no recovery loop respawns a stopped seat; no
external effect is duplicated. The live host shutdown and reboot
acceptance is operator-run after review and activation.

This branch is stacked on INFRA-327's candidate so it reuses the
current-intent fence; it is refreshed onto main once INFRA-327 merges.
Migration 0100 leaves 0099 to INFRA-331.

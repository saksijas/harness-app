# INFRA-331: decommission an empty project duo

## Outcome

One owner-scoped, idempotent transition retires a project Builder/Merger
duo whose unfinished work graph has moved to another duo. It fails
closed with zero writes unless the project provably owns nothing, and it
retires or fences every owned identity atomically before any external
surface is closed.

## Live case

`harness-runtime-environments` was folded into `agent-orchestration`.
The read-back at the time of this change:

| Surface | State |
| --- | --- |
| project team | generation 1, ready, Builder on max-b, Sol thread generation 1 |
| cells | one active development cell, 364 failed cells |
| worker bindings | one active, 365 retired |
| channel registrations | one active |
| cmux surface bindings | one active (generation 3), 366 closed |
| reviewer channel | ready, zero reviews, zero settlements |
| admitted issues | INFRA-323 done; claim closed; lease reclaimed |
| still-live authority | INFRA-323's assignment packet acknowledged; one active handoff permit |
| historical residue | 364 pending blocked wakes, 364 pending work-ready channel events, about 1,070 published maintenance receipts, all on failed sessions |
| config | absent from projects.yaml and the roles topology |

The residue on failed sessions is evidence, not work. The separate
INFRA-328 sweep owns it and this transition never runs it.

## The transition

`project_decommission.decommission_project` runs one `BEGIN IMMEDIATE`
transaction. Every predicate is re-proven on that connection right
before the writes; a concurrent admission, claim, packet, wake,
correction, or team change is itself a write that must wait for the
lock, so it either lands first and refuses the decommission, or lands
after and is refused by `project_is_decommissioned`.

Refusals, each with zero writes:

| Code | Meaning |
| --- | --- |
| `EVIDENCE_REQUIRED` | a blank evidence field |
| `CONFIG_PRESENT` | the project is still declared in projects.yaml or the roles topology |
| `GENERATION_MISMATCH` | no team at that generation, or another live generation exists |
| `NOT_LIVE` | the team at that generation is already terminal |
| `CHECKPOINT_UNPROVEN` | the merge checkpoint SHA is not a recorded runtime activation |
| `CLEANUP_UNPROVEN` | the cleanup receipt is not a worktree reclaim or cleanup journal entry for the project |
| `FOLD_UNPROVEN` | the fold destination is the same project or has no ready team |
| `REMAINING_WORK` | any blocker below |
| `CAS_DRIFT` | a fenced row changed inside the transaction |

Blockers are scoped to live identities: non-terminal admitted issues,
active claims, unreclaimed leases, started children and pending wakes
on live sessions, lead-actionable published control operations on live
sessions, non-terminal packets on live cells, non-terminal reviews,
unsettled settlements, pending corrections, pending operator decisions,
and pending external effects naming the project. Reviewer-owned output
is project-scoped and counts too: every `wake_deliveries` row still
`pending`, `claimed`, `delivered`, `admitted`, `review_held`, or
`stalled` (a stalled wake is retryable, so it still owns its candidate)
blocks as `reviewer_wake`, and every `submitted_verdicts` row still
`submitted` blocks as `verdict`. Terminal wakes (`completed`, `deferred`,
`rejected`) and settled verdicts are preserved history and never block.

Effects in the same transaction:

1. Team row retired with the evidence recorded as its reason.
2. Each live cell moved to `retired`, its worker binding retired, active
   handoff permits revoked, live assignment packets retired, channel
   registrations closed, and active cmux surface bindings parked
   `residual` with the external close still pending.
3. Profile leases for the project released.
4. Reviewer channel retired and an `intended` Sol task retirement row
   recorded.
5. One `project_decommissions` receipt with the retired counts, the
   preserved history counts, and the pending external closes.

An idempotent retry finds the receipt and returns the same outcome.

## External closes after commit

`close_external` replays the receipt: close each cmux workspace and mark
its binding closed, archive the Sol task and mark the retirement
archived, and remove the session's channel launch files. Every step
records `closed` or `uncertain`; the receipt state moves to `closed`
only when all are confirmed, otherwise it stays `partial` and
`project-decommission recover` replays it. A failed external close
never rolls back durable ownership.

The receipt is never trusted on its own. Immediately before each
destructive call, one `BEGIN IMMEDIATE` re-reads the receipt and
re-proves the step's current ownership on the live rows:

| Step | Must still hold | Otherwise recorded `uncertain` as |
| --- | --- | --- |
| `cmux_surface` | the binding is this project's `residual` binding on that workspace, and no binding of any project or role holds the workspace `active` | `binding_missing`, `binding_state:<state>`, `rebound:<binding_id>` |
| `sol_task` | the retirement is this project's `intended` retirement of that thread, and no non-retired reviewer channel or live team of any project uses the thread | `retirement_missing`, `retirement_state:<state>`, `reused:<project_key>` |
| `channel_launch` | the session has no live cell and no active channel registration in any project | `session_reused:<id>` |

A step that fails re-proof makes no external call: the new owner is
never closed, archived, or cleaned. A missing channel-launch
collaborator (the CLI composes `None` when node or the launcher is
unavailable) is recorded `uncertain` with detail
`no channel launcher composed`, never `closed`; a later recovery with
the launcher performs the cleanup once.

The same transaction claims the step. The claim is a `pending`
`external_effects` row on the exact resource (`cmux_workspace:<uuid>`,
`sol_thread:<id>`, `lead_session:<id>`) plus the claim token, time,
owner pid, and effect id on the receipt item. That row is the
resource-scoped fence: every supported ownership writer consults it
inside its own write transaction and refuses while it is pending. A cmux
binding insert or rebind refuses as a binding conflict, a reviewer
channel thread binding or adoption and a team's Sol binding refuse as an
uncertain thread, and a new cell or channel registration on the session
refuses. No new owner can commit onto a resource whose destructive
close is executing.

Elapsed time never releases a claim. A second replay leaves a claimed
step untouched while the owning process is alive or cannot be proven
dead. Once the owner is proven dead, the replay reconciles the effect
before anything else: a positive probe (the live cmux workspace list, a
task-archived probe) that proves the effect applied settles the step
`closed` with no call; proof that it did not apply lets the replay take
the same fence row over and execute once; an unknown outcome leaves the
step `uncertain` and fenced with nothing re-executed, and the honest
detail names the dead owner. The CLI composes no task-archived probe
today, so a dead owner's Sol archive stays uncertain until one exists.

A call that finishes by raising releases the claim but keeps the fence
row pending, because the effect may or may not have applied; an
ordinary retry re-proves, re-claims the same row, and settles it. After
the awaited effect, the outcome, the fence-row completion, and the
per-resource transition (binding `closed`, retirement `archived`) are
written in one transaction only if the claim still stands; otherwise
only a `claim_lost` journal entry is written, so a late completion can
never mark a resource another replay or owner now holds. A `closed`
step is skipped on every later replay, so no effect is ever repeated.

## Creation guards

After the commit, `QueueService.admit`, `WorkClaims.open_in`,
`SubagentPackets.create`, and `LeadTerminalWakes.commit` refuse for a
project with a retired team and no live team. The two producers of
reviewer work are fenced on the same authority inside their own write
transactions: `CodexMerger.register_wake` refuses with the registration
state `project_decommissioned` (queue delivery reports it undelivered
and never retries) and `MergerTurnService` refuses to persist a verdict.
Because the decommission runs under `BEGIN IMMEDIATE`, a racing producer
either commits first, in which case its row blocks retirement, or sees
the retired team and refuses. Concurrent creation is a zero-effect
refusal.

## Operator sequence for the live case

1. Confirm the desired configuration already omits the project.
2. Run the reviewed, activated command:

```
hermes-orchestrator project-decommission harness-runtime-environments \
  --generation 1 \
  --merge-checkpoint <activated merge sha> \
  --cleanup-receipt <worktree.reclaimed event id for the INFRA-323 lease> \
  --fold-destination agent-orchestration \
  --fold-reference "milestone: Work survives session and custody changes" \
  --close-external --json
```

3. If the receipt is `partial`, run `project-decommission recover`.
4. Verify the other project teams are byte-identical to the baseline
   read taken before the run: `agent-orchestration` generation 1 ready,
   `pr2`, `harness-lab`.

This change adds migration 0105 (`project_decommissions`), renumbered
from 0099 when the branch was rebased onto current main: main's own
lineage (INFRA-327's 0098 through INFRA-336's 0104) had already reached
0104 and intentionally left 0099 vacant, so this migration takes the
next free slot, 0105, after the rebase.

## Dry run on a read-only clone of the live database

Run on 2026-09-14 against a `.backup` clone (never the live file), with
the live configuration (`agent-orchestration`, `harness-lab`, `pr2`), the
activated merge `2b1ccde` as the checkpoint, and the INFRA-323 lease's
`worktree.reclaimed` event as the cleanup receipt:

| Result | Value |
| --- | --- |
| outcome | decommissioned, receipt state `committed` |
| retired | 1 cell, 1 worker binding, 1 profile lease, 1 channel registration, 1 surface binding, 1 permit, 1 assignment, 1 reviewer channel |
| preserved | 364 failed cells, 364 historical pending wakes, 1,074 historical control operations |
| external pending | channel launch files, one cmux workspace, one Sol task |
| other teams | `agent-orchestration` team row byte-identical before and after |
| journal | 10 events appended |

The still-acknowledged INFRA-323 assignment packet and the active
handoff permit on the live cell were fenced (retired and revoked) rather
than treated as remaining work, since their issue is terminal.

# INFRA-281 candidate notes

## Overview

Five slices, one branch (`feature/infra-281`), against the INFRA-302
visible-takeover staged-transfer path:

- **S1** — proof-only: the staged takeover completes across a legitimate
  immutable-runtime-generation prompt-path change (a `ChannelTrustAnchors`
  rebind, not drift), and stays refused for a genuine non-canonical drift.
  No production code change.
- **S2** — cosmetic phase labels: the staged successor's pane is renamed
  "(starting replacement)" and the retiring incumbent's "(retiring)"
  during a visible takeover, so an operator watching cmux can tell the two
  panes apart mid-rotation. Best-effort, never fails the rotation.
- **S3 / S3b** — an unreconciled native input (`lead_input.received`) and a
  predecessor's still-started child both follow the seat to the successor
  on rotation, using the existing `readdress_to_session` and
  `assignment.rebound` mechanisms respectively. See the sections below
  (unchanged from before S4/S5).
- **S4** — the rotation's own completion report now DERIVES and surfaces
  two facts the operator previously had no visibility into: whether the
  successor has durably committed to the continuation
  (`successor_acknowledged`) and whether the retired incumbent's own
  cmux pane/session close is still outstanding (`incumbent_close_pending`).
- **S5** — this document, plus the operator-runbook check below.

### Decisions

- **D1** — INFRA-513's split of worker occupancy into buckets B/C is
  explicitly OUT of scope here; Finding A below (reserved
  `subagent_packets` counted by `cell_id` rather than the cell's current
  `session_id`) is a follow-up owned by INFRA-359, not fixed in this
  branch.
- **D2** — a pending native input on rotation is CARRIED to the successor
  and reported, never refused. Rotation never blocks on unreconciled
  input; the successor's own `work_context` fence is what makes the carry
  visible and actionable.
- **D3** — `RotationReport.successor_acknowledged` and
  `incumbent_close_pending` (S4) are DERIVED from existing durable state
  on every read (`handoffs.state`, `cmux_surface_bindings` residual rows)
  rather than journaled as new events. A replayed `rotate-lead` re-derives
  the identical answer from the same rows; nothing new needs recovery
  logic of its own.

## Slice 1: staged takeover across a changed immutable prompt path (proof only)

Tests only (`tests/test_lead_rotation.py`, `tests/test_channel_trust.py`);
`src/hermes_orchestrator/lead_rotation.py` is untouched by this slice.

- `test_staged_takeover_completes_with_rebound_trust_across_a_changed_immutable_prompt_path`
  drives a real `rotate()` where the replacement's `ChannelTrustAnchors`
  rebind lands on a NEW immutable runtime generation's canonical prompt
  path (`/opt/hermes/runtimes/<generation>/prompts/claude-lead.md`) — a
  legitimate generation bump, not drift. The staged transfer still
  completes, reports `trust="rebound"`, promotes the replacement, and
  retires the incumbent's now-superseded anchor.
- `test_staged_takeover_refuses_a_non_canonical_replacement_path` proves
  the inverse: a genuine non-canonical drift keeps the transfer refused at
  `phase="channel_trust"`, leaves the incumbent seated with its anchor
  untouched, and never promotes or closes the staged residual seat.
- Both build their cells via `make_cells_with_replacements(..., now=` real
  wall clock `)` rather than the frozen-`NOW` fixture, because
  `cells.rotate` proves the staged seat's first-turn permit against real
  wall-clock time; a frozen historical `NOW` makes the permit look already
  expired and wrongly refuses at `phase="seat_pid"` before trust is ever
  checked.
- `tests/test_channel_trust.py` separately confirms
  `ChannelTrustAnchors.rebind` applies the same `_require_no_symlinks`
  guard as `capture()` when re-measuring at a new entry path, with zero
  database mutation and the predecessor left active on refusal.

## Slice 2: phase-labeled panes during a visible takeover

`src/hermes_orchestrator/cmux_surfaces.py`,
`src/hermes_orchestrator/builder_seats.py`,
`src/hermes_orchestrator/lead_rotation.py`.

### Contract

| | |
|---|---|
| Entry | `CmuxLeadSeater.stage` (rename incumbent to "(retiring)" before launching the staged seat); `LeadRotation._completion_report` (required `seater.relabel_promoted` call, invoked once the active lead for the cell is durably the reported `binding_id` — both on the call that itself just committed the transfer and on the resumed re-seat that revisits an already-promoted binding after a crash, via the shared `_relabel_if_promoted` helper — restoring the promoted seat's plain title) |
| State change | Cosmetic only: the cmux pane title. No durable row changes. |
| Identity | The binding being (re)titled — incumbent on stage, promoted replacement on relabel. |
| Retry | Idempotent by construction: every rename is best-effort (exceptions suppressed) and never fails the rotation; a replay simply re-issues the same rename. |
| Refusal | None — a rename failure is swallowed, never surfaced as a rotation refusal. |
| Interrupted external action | If staging is abandoned before `cells.rotate` ever commits (e.g. `RotationBlocked`), `LeadRotation._completion_report`'s except-branch relabels the still-active incumbent back to its plain title (via `_relabel_if_promoted`) rather than leaving a live, un-retiring seat cosmetically stuck as "(retiring)" until an unrelated later rotation happens to fix it (INFRA-281 pre-submit critique finding 3). |
| Follow-on transition | `relabel_promoted` is a required method on the seater protocol (declared on `SeatEnsurer` next to `close_retired`, and on `ReseatSeater` as a documented no-op), called unconditionally — no `getattr` guard. It fires whenever the active lead is the reported `binding_id`, regardless of whether this call is the one that committed the transfer (`commit_transfer=True`) or a resumed re-seat after a crash (INFRA-281 pre-submit critique finding 2 and finding 4). |

`builder_seats.lead_surface_titles` now also recognizes the
phase-suffixed titles ("(starting replacement)", "(retiring)") so seat
discovery still matches mid-rotation panes rather than losing track of a
seat because its title temporarily carries a suffix.

### Proofs

- `tests/test_cmux_surfaces.py`: `CmuxLeadSeater` unit coverage for the
  normal stage/promote sequence and the abandon-and-restore path.
- `tests/test_builder_seats.py`: `lead_surface_titles` matches
  phase-suffixed titles.
- `tests/test_lead_rotation.py`:
  `test_visible_takeover_relabels_the_promoted_seat_before_retiring_the_incumbent`
  proves `relabel_promoted` fires exactly once, for the promoted binding,
  AFTER the transfer is durably journaled and BEFORE `close_retired` —
  through a real `rotate()` call, against a `_RelabelingRecordingSeater`
  fake that overrides the base `RecordingSeater`'s no-op `relabel_promoted`.
  Every other passing test in the module uses the plain `RecordingSeater`
  (whose `relabel_promoted` is a documented no-op), proving the now-required,
  unconditional call is harmless for a seater that does not care about it.

## Slice 3: an unreconciled native input follows its seat through rotation

A `published` `lead_input.received` control row is the continuation fence
(`intent_revision.unreconciled_inputs`). Before this slice it stayed
addressed to the retired session, so the successor had no fence and the
predecessor had a fence it could never clear. Now it moves to the
successor on rotation, the same way `coordinator.instruction` already
moves through `ControlOperations.readdress_to_session` (INFRA-421).

### Contract

| | |
|---|---|
| Entry | `cells.rotate` -> `CellService._finalize_transfer` |
| State change | `control_operations.session_id` (and `updated_at`) on `published` rows of `SEAT_FOLLOWING_CONTROL_KINDS` for the cell, plus one `control_operation.readdressed` event per moved row (`{cell_id, kind, from_session_id, session_id}`) |
| Identity | `cell_id`, `state = 'published'`, `session_id != successor` |
| Retry | Idempotent. Each row is a compare-and-set on `state='published' AND session_id=<old>`. A replayed rotate, the recovery pass, or a successor Stop-hook poll (`LeadIntakePoll.next_offer`) moves nothing and emits no event. |
| Refusal | None. The rotation never refuses because inputs are pending. |
| Competing mutation | A concurrent `reconcile_input` on the predecessor. Both sides take BEGIN IMMEDIATE and use a `state='published'` compare-and-set, so exactly one wins per row. If the predecessor wins, the row stays acknowledged on the predecessor and is not moved. If the rotation wins, the predecessor's reconcile is refused (not its seat's row) and the successor reconciles it. |

### Design points

- `SEAT_FOLLOWING_CONTROL_KINDS = PANE_INDEPENDENT_CONTROL_KINDS | {"lead_input.received"}`
  is a separate set. `PANE_INDEPENDENT_CONTROL_KINDS` is unchanged, so
  lead_intake pane and channel delivery semantics are unchanged. The union
  keeps `readdress_to_session` moving `coordinator.instruction` exactly as
  before. One readdress path covers both kinds.
- The move runs inside the `_finalize_transfer` transaction, on the same
  connection as the seat swap (`readdress_to_session_in`). A crash cannot
  leave the seat transferred but the fence left behind, so the recovery
  pass needs no extra call. Transfers finalized before this slice heal on
  the successor's first intake poll.
- `reconcile_input` accepts a carried row. Its own-prompt lookup and its
  superseded/stale "newer human input" checks cover the current session
  plus every `from_session_id` named in the row's
  `control_operation.readdressed` events. A prompt on the successor can
  therefore mark a carried prompt `stale` or `superseded`.
- Reporting (informational only):
  - `request-rotation` and `submit-handoff` return `pending_native_inputs`
    (the unreconciled ids on the current seat) with a one-line note.
  - `rotate-lead` returns `carried_native_inputs` (the ids readdressed to
    the replacement session).
- `work_context` is unchanged. It reads `unreconciled_inputs(session)`,
  which now includes the carried row.

### Proofs (`tests/test_seat_input_rotation.py`, real entry points)

- After the staged rotate, `unreconciled_inputs(successor)` names the same
  operation id and the predecessor's list is empty. The successor's
  `work_context` lists it and is fenced. A predecessor reconcile is
  refused. A successor `no_change` through the CLI handler succeeds and
  unfences the successor.
- A carried input can be marked `stale` only after a newer prompt on the
  successor.
- Replaying the rotate twice plus a successor poll gives exactly one
  readdressed event and an unchanged row.
- If the predecessor reconciles before the transfer, it wins the row and
  nothing is carried.

### Item 6: predecessor workers after rotation

Setup: a predecessor with a started `lead_children` row (with a launch
binding) and a reserved subagent packet, followed by the staged rotate.

- Passes: the packet stays in `residual_completion.observe_residuals`.
- Finding A (strict xfail, owner INFRA-359): `active_workers` still
  counts 1 for the cell, because reserved `subagent_packets` are counted
  by `cell_id`. The retired predecessor's reservation takes a Builder
  slot on the successor. A possible fix is to scope reservations by the
  cell's current `session_id`, as `lead_children` already is. This is
  worker occupancy, which INFRA-359 owns; 281 leaves the xfail in place
  (`test_predecessor_reservation_is_not_a_successor_worker`).
- Finding B (fixed in this slice): the predecessor's still-started child
  used to drop out of `observe_residuals`. `_observe_children` scopes by
  the issue's live assignment sessions, and `rebind_cell_in` moved the
  assignment to the successor. See the contract below.

## Slice 3b: a retired predecessor's started child stays a residual

`_observe_assignments` now returns the live assignments' sessions plus
every session those assignments were rebound from. The link is the
existing `assignment.rebound` event (aggregate `lead_assignment`, payload
`from_session_id` -> `to_session_id`), written by
`LeadAssignments.rebind_cell_in` inside the rotation's
`_finalize_transfer` transaction. No new table or column. Each rotation
hop writes its own event, so a chain of rotations covers every
predecessor.

### Contract

| | |
|---|---|
| Operation | `residual_completion.observe_residuals` (read-only), child residuals |
| Entry | `CompletionBarrier.check_in` / `guard_done_in` / `dispose_in`, `residual_dispositions` and `reviews` callers of `observe_residuals` |
| State change | None. Reads `lead_assignments`, `events` (`assignment.rebound` via `events_aggregate_idx`), `subagent_packets`, `lead_children`, `lead_child_invocations`. |
| Identity | The child's own session must be a live assignment session of the issue or a `from_session_id` of one of those assignments' `assignment.rebound` events. It must still be BOUND (or AMBIGUOUS) to a `(session_id, tool_use_id)` pair of a nonterminal packet of THIS issue. That pairing is unchanged, so a wider session set cannot attribute another issue's child. |
| Retry | Read-only; repeated observation returns the same inventory. A replayed rotate writes no second `assignment.rebound` (`rebind_cell_in` only moves rows still on the old session), and a duplicate event would only repeat a session already in the set. |
| Refusal | None. |
| Follow-on transition | When the child settles (`LeadChildTracker.child_completed` on the predecessor session), it leaves the inventory and stops blocking completion. |

Cases skipped: stale input and competing mutation do not apply to a
read-only observer. An interrupted rotation cannot leave the assignment
moved without its event, because both are written on one connection.

### Proofs (`tests/test_seat_input_rotation.py`, real rotate + `observe_residuals`)

- `test_predecessor_started_child_stays_a_residual_after_rotation`
  (was the strict xfail): after the staged rotate the ENG-9 assignment
  no longer names the predecessor, and the child is reported as
  `started`, blocking. It fails on the pre-fix source.
- `test_predecessor_child_leaves_the_residuals_once_it_settles`: the
  child is present, `child_completed` on the predecessor marks the row
  `completed`, and it is gone from the inventory.

### Caveats

- `work_context` has no residual or child surface, so there is no
  work-context assertion to make for this finding. The successor sees
  occupancy through `active_workers` (finding A, INFRA-359).
- The terminal-ownership finalizer (`terminal_ownership._child_hold`)
  never scoped children by assignment session, so it had no equivalent
  defect and is unchanged.

## Slice 4: the completion report derives successor-acknowledged and incumbent-close-pending

`src/hermes_orchestrator/lead_rotation.py`, `src/hermes_orchestrator/cli.py`.

### Contract

| | |
|---|---|
| Entry | `LeadRotation._completion_report` (fresh completion) and `LeadRotation._already_completed_report` (replay); surfaced by the `rotate-lead` CLI printer |
| State change | None new (decision D3). `_resolve_incumbent_close` retries the idempotent `seater.close_retired` for any binding `CmuxSurfaceBindings.takeover_residual_for_cell` still reports residual for this cell — the same durable predicate `CmuxResidualSweep` already reads, and the same effect a daemon tick would eventually apply. This is the one exception to "the report is a pure read": it retries a cleanup that is itself idempotent (a `close_retired` that succeeds moves the binding from `residual` to `closed`; calling it again on an already-closed binding is never reached, since `takeover_residual_for_cell` would no longer return it). |
| Identity | `cell_id` for the incumbent-close query; `handoff_id` for the successor-acknowledgment query (`handoffs.get(handoff_id).state == "acknowledged"`, written by `HandoffService.acknowledge`, called by the replacement session). |
| Retry | Idempotent. Both fields are re-derived from the same durable rows on every call — a replayed `rotate-lead` (routed through `_already_completed_report`'s fast path) reports the identical answer, and retries the incumbent close until it converges. |
| Refusal | None. Neither field can cause a refusal; they are informational, attached only to a report that is already `ok=True`. |
| Interrupted external action | A crash (or transient cmux denial) between the `project_cell.rotated` commit and `close_retired` completing leaves the incumbent's binding `residual` — durably safe (never active, never silently lost) — and `incumbent_close_pending=True` on that report. The NEXT call for this cell (whether it lands in `_completion_report`'s own resume path or `_already_completed_report`'s replay path) retries the close. |
| Competing mutation | Not applicable — this is a read-then-idempotent-retry, not a compare-and-set over contested state; two concurrent callers both retrying `close_retired` on the same already-closed binding is safe because `residual_for_cell` stops returning it the moment it closes. |
| Follow-on lifecycle transition | Once `close_retired` succeeds, the binding is `closed` and no longer appears in `residual_for_cell`; every later report for this cell (this rotation's replay, or a future rotation's) reports `incumbent_close_pending=False`. |

### Design points

- `RotationReport` gains two fields, both defaulting `False` for
  backward compatibility with existing constructors/fixtures:
  `successor_acknowledged` and `incumbent_close_pending`.
- `_resolve_incumbent_close` reads
  `CmuxSurfaceBindings.takeover_residual_for_cell(cell_id)` — a new query,
  narrower than the pre-existing `residual_for_cell(cell_id)`. Both match
  'residual' `role == "lead"` rows for the cell, but a plain
  `residual_for_cell` scan also matches an ordinary `ensure()`
  write-ahead residual (reason `"activation_pending"`, written by
  `bind_intent` before any seat — not just a takeover replacement —
  promotes) for a seat still mid-launch, which is not a retirement at
  all. `takeover_residual_for_cell` reads each residual lead binding's
  most-recent transition reason from `events` (the same way
  `retired_surfaces()` already does) and filters to exactly
  `"takeover_close_pending"` — what `CmuxSurfaceBindings.swap_within`
  writes the instant a visible takeover (INFRA-302) commits — so a
  concurrent, unrelated ordinary reseat's crash-mid-launch residual is
  never mistaken for this cell's own retired incumbent (INFRA-281
  pre-submit critique finding 1). Review correction eebec598 packet 2:
  the match is now "the binding's event history contains the
  `takeover_close_pending` transition" (see the packet 2 section below),
  so a retired incumbent keeps matching for as long as it is residual.
  The original in-line `close_retired(incumbent)` call inside
  `_completion_report`'s own `commit_transfer` branch is left in place
  unchanged (still the first attempt, on the same call that committed
  the transfer) — confirmed still necessary: dropping it in favor of
  relying solely on `_resolve_incumbent_close` at the tail breaks
  `test_duplicate_rotation_refused_while_owner_stalled_retiring_the_incumbent`,
  which asserts the completion journal is not yet written while stalled
  inside that direct call, i.e. production depends on the close being
  attempted BEFORE the completion journal, not only after it (INFRA-281
  pre-submit critique finding 5, tried and reverted). `_resolve_incumbent_close`
  is what makes a SECOND attempt (this call's own retry, or a later
  replay's) converge if the first one failed.
- `_already_completed_report` changed from a pure read to `async def`
  because it now performs this one retry. Its "zero state changes"
  contract is reinterpreted narrowly: no ROTATION-level effect (no new
  transfer, no new journal event), but the idempotent incumbent-seat
  cleanup that any later call would perform anyway.
- The `rotate-lead` CLI printer (`cli.py`, `already_completed` branch and
  the terminal success branch) prints both fields via direct attribute
  access (`report.successor_acknowledged` / `report.incumbent_close_pending`),
  not a `getattr(..., None)` guard. Both fields are non-optional on
  `RotationReport` (default `False`, decision D3), so a `getattr` guard
  only masked a real fixture gap rather than expressing an actually
  optional field; `tests/test_cli.py`'s `_FakeRotationReport` fixture
  already declares both fields (default `False`, matching the real
  dataclass) so every construction site satisfies direct access
  (INFRA-281 pre-submit critique finding 4).

### Proofs

- `tests/test_lead_rotation.py`:
  - `test_completion_report_derives_successor_acknowledged_and_incumbent_close_pending`
    — normal success: `successor_acknowledged=True`,
    `incumbent_close_pending=False`.
  - `test_replayed_completion_report_rederives_the_identical_successor_and_close_fields`
    — a replay (simulated via the same crash-before-dequeue durable shape
    `test_crash_between_completion_and_dequeue_releases_the_item_exactly_once_on_replay`
    already uses: a `rotation_queue` row re-inserted naming the completed
    handoff) reports the identical fields through
    `_already_completed_report`, with no second seat call and no second
    `project_cell.rotated` journal entry.
  - `test_crash_between_rotate_commit_and_close_retired_reports_pending_then_a_rerun_converges`
    — a `_DenyingCloseSeater` (a `RecordingSeater` whose `close_retired`
    can be toggled to fail without marking the binding closed) proves the
    first call reports `incumbent_close_pending=True` with the incumbent
    binding left `residual`, and a rerun (same crash-before-dequeue shape,
    `allow_close` flipped back on) converges: `incumbent_close_pending=
    False`, the binding `closed`, `close_retired` called exactly once,
    and still exactly one `project_cell.rotated` event throughout.
- `tests/test_cli.py`:
  `test_rotate_lead_prints_successor_acknowledged_and_incumbent_close_pending`
  and
  `test_rotate_lead_already_completed_prints_successor_acknowledged_and_incumbent_close_pending`
  drive the real `rotate-lead` CLI command end to end (through
  `_install_fake_lead_rotation`) and assert both fields appear in the
  JSON payload (`dataclasses.asdict`) and the human-readable line, in
  both the terminal-success and `already_completed` branches.

## Slice 5: docs and live-check ledger

### Finding A (owned by INFRA-359, not fixed here)

`test_predecessor_reservation_is_not_a_successor_worker` stays a strict
`xfail`: `active_workers` still counts 1 for a retired predecessor's
still-reserved `subagent_packets` row, because reservations are counted
by `cell_id` rather than the cell's current `session_id` (unlike
`lead_children`, which already scopes by session). A possible fix is to
scope reservations by session the same way; that is worker occupancy,
which INFRA-359 owns (decision D1). 281 leaves the xfail in place.

### Operator runbook check

Grepped `docs/` for `rotate-lead`. No dedicated operator runbook for
lead rotation exists — the hits are all design/diagnosis notes
(`infra-302-failed-launch-reseat.md`, `infra-295-composed-resume-command.md`,
`infra-263-replacement-seat-trust.md`, `infra-303-channel-recovery-and-wake-admission.md`,
`infra-328-failed-launch-recovery.md`, plus archived planning docs) or
architecture/spec references, none of which are a step-by-step operator
guide. The `docs/operations/` runbooks that are closest in spirit
(`restart-stalled-lead.md`, `reboot-surviving-seat-recovery.md`) do not
mention `rotate-lead` at all. Nothing to update.

### `test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`

Checked whether S2's phase-suffixed titles broke this test
(`tests/test_cli.py -k "title_only_suffix or orchestrator_workspace"`).
It fails identically at the INFRA-281 merge-base commit (`8bc9c127`, main,
before any of this branch's slices) — `outcome == 'adopted'` instead of
the expected `'identity_reconciled'`. Pre-existing on main, unrelated to
`orchestrator_workspace`'s own title-suffix handling (a different code
path from `builder_seats.lead_surface_titles`); not a regression from S2
and not fixed by this branch.

### Live checks still owed (not exercisable in the test suite)

- A real staged rotation after an actual immutable-runtime-generation bump
  (a new `runtimes/<generation>/prompts/claude-lead.md` deployed) —
  proving the S1 rebind-vs-drift distinction against a genuine new
  generation, not a synthetic path string.
- A native `lead_input.received` input genuinely carried across a live
  rotation, confirmed on the successor's real `work_context` fence (S3).
- A daemon killed between the `project_cell.rotated` commit and
  `close_retired` completing on a live host, confirming the incumbent's
  cmux pane is left exactly `residual` (never active, never orphaned open)
  and that the next `rotate-lead` (or `CmuxResidualSweep` tick) converges
  it to closed (S4).

## Correction eebec598, packet 2: a retired incumbent matches for as long as it is residual

`CmuxSurfaceBindings.takeover_residual_for_cell` used to match only when
the binding's LATEST `cmux_binding` reason was `takeover_close_pending`,
so one failed sweep tick (`retired_surface_close_failed:<n>`) or a
draft hold hid the still-open incumbent and `rotate-lead` stopped
retrying it. It now matches a residual lead binding of the cell whose
event history CONTAINS the `takeover_close_pending` transition
`swap_within` writes, whatever was appended since. The `ensure()`
write-ahead residual (`activation_pending`) never carries that
transition, so it stays excluded.

- Entry point: `LeadRotation._resolve_incumbent_close` (every complete
  and `already_completed` report).
- State change: none (read only).
- Identity: `state='residual'`, `role='lead'`, the exact `cell_id`, and
  the takeover transition on that exact `binding_id`.
- Replay: every replayed rotate-lead re-reads and retries until the row
  is `closed`.
- Proofs: `test_failed_sweep_tick_keeps_incumbent_close_pending_and_retried`
  and `test_resolve_incumbent_close_ignores_an_unrelated_write_ahead_residual`
  (both `tests/test_lead_rotation.py`).

## Correction eebec598, packet 3: a retiring pane's draft is never discarded

Before closing a takeover-retired lead workspace, both close paths --
`CmuxLeadSeater.close_retired` and `CmuxResidualSweep.tick`, which closes
directly -- run one helper, `_draft_close_hold`. It reads the pane
(`read_screen` on the binding's surface; the close needs only the
workspace uuid, so read and close are separate cmux calls) and returns:

- `takeover_draft_pending` when `cmux.staged_draft_line` finds a staged,
  unsubmitted draft (the detector `CmuxAdoptionBarrier` already uses);
- `takeover_draft_unverified` when the read fails ambiguously: a draft
  cannot be ruled out, so the close is held rather than attempted (fails
  closed);
- nothing, and the close proceeds -- including when the read fails but
  cmux's live-workspace listing (`live_workspace_uuids`) answers and no
  longer contains the workspace. There is no pane, so no draft can be
  lost. cmux has no typed not-found error; this is the same
  vanished-workspace evidence `_resolve_residual_bindings` already uses.
  If the listing also fails, or still lists the workspace, the failure is
  ambiguous and holds as `takeover_draft_unverified`.

On a hold, nothing is closed and the draft is never touched. The binding
stays exactly `residual`, and the hold is journaled through the existing
`record_residual_reclaim_attempt` (no state change, no draft store) --
but only when it differs from the binding's latest reason, so a draft
held across many ticks or replays writes one receipt. A cmux close
denial in `close_retired` now also journals the shared numbered
`retired_surface_close_failed:<n>` receipt (the counter the sweep
already used), so the latest reason always names the current blocker.

In the sweep, a held pane is not a close attempt: it never counts toward
`max_per_tick`, so a long-held draft never starves other residual
reclaims. The sweep draft-checks ONLY takeover-retired bindings -- those
whose history contains `takeover_close_pending`, the same predicate
`takeover_residual_for_cell` matches (`CmuxSurfaceBindings.
is_takeover_retired`, sharing one SQL fragment). Every other retired
residual lead keeps its pre-INFRA-281 sweep behavior exactly: its screen
is never read, and it is closed or counted as a numbered close failure
as before. `close_retired` is only ever called for takeover incumbents,
so it always runs the check. When a gone workspace proceeds to close,
the real `close-workspace` call may itself fail on the missing
workspace; that is the ordinary `retired_surface_close_failed:<n>` path
(not a draft hold), and `_resolve_residual_bindings` marks such a
vanished residual lost as before.

Surfacing: `RotationReport.incumbent_close_hold` is `None` unless the
close is pending, and otherwise `draft_pending`, `draft_unverified` or
`close_failed`, derived from the retired binding's latest reason
(`cmux_surfaces.takeover_close_hold`) on both `_completion_report` and
`_already_completed_report`. `rotate-lead` prints it with its clearing
action. For a draft hold that action is: submit or clear the draft in
the retiring pane, then rerun `rotate-lead`. Clearing is operator-only:
agents cannot type into panes. This candidate has no override, so a
draft that is never cleared keeps the incumbent pane open and
`incumbent_close_pending=True` indefinitely.

- Entry points: `rotate-lead` (`LeadRotation.rotate` -> `close_retired`
  after the commit, and `_resolve_incumbent_close` on every complete or
  replayed report) and the daemon's `CmuxResidualSweep.tick`.
- State change: none on a hold (one journal receipt per new hold
  reason); `residual` -> `closed` only after cmux confirms the close.
- Identity: the exact retired `binding_id`'s own surface is read and its
  own workspace uuid closed.
- Replay/recovery: each replay re-reads the pane; once it is clear, the
  next replay or tick closes it once.
- Refusal: a draft, an ambiguously unreadable pane or a cmux denial
  keeps the close pending; nothing raises into the rotation or the tick.
- Proofs (`tests/test_lead_rotation.py`, real `CmuxLeadSeater` over a
  `FakePort` with per-pane mutable screens):
  `test_rotate_lead_holds_the_incumbent_close_for_a_staged_draft_until_cleared`
  (held with `draft_pending`, still held on replay with one receipt,
  closed exactly once after the screen clears) and
  `test_rotate_lead_holds_the_incumbent_close_when_its_screen_is_unreadable`
  (a live but unreadable pane: held as `draft_unverified` by rotate-lead
  and the sweep, never closed) and
  `test_rotate_lead_closes_the_incumbent_whose_workspace_is_gone_on_read`
  (read fails and cmux no longer lists the workspace: closed, not held). `tests/test_cmux_surfaces.py`:
  `test_residual_sweep_draft_hold_is_idempotent_and_never_starves_reclaims`,
  `test_residual_sweep_holds_a_staged_draft_pending_instead_of_closing`,
  `test_close_retired_holds_a_staged_draft_pending_then_closes_once_cleared`,
  `test_close_retired_leaves_the_row_residual_on_a_cmux_error`,
  `test_residual_sweep_never_draft_checks_a_non_takeover_residual`
  (unreadable, even draft-showing, non-takeover residual still closed,
  screen never read), `test_residual_sweep_holds_a_live_takeover_pane_whose_read_fails`,
  `test_residual_sweep_holds_when_the_live_listing_also_fails`,
  `test_residual_sweep_closes_a_takeover_residual_whose_workspace_is_gone`
  and `test_close_retired_closes_when_the_workspace_is_gone_on_read`
  (gone on read: closed, not held).
  `tests/test_cli.py`: the rotate-lead printer tests assert the hold and
  its clearing action.

## Correction eebec598, packet 4: one label mechanism

`CmuxLeadSeater._apply_stage_phase_labels(cell_id, staged)` is now the
only place the phase labels are applied. It derives them from the cell's
binding pair: the staged residual successor "(starting replacement)",
the distinct active incumbent "(retiring)"; a no-op once the staged row
is no longer residual. `stage()` calls it after a fresh `_launch` and on
the reuse branch (a retry after a refused transfer restored the
incumbent's plain title, or a rerun after a restart). The fresh path's
inline "(retiring)" rename and `_activate_lead_seat`'s
"(starting replacement)" title are gone; `_activate_lead_seat` renames
only an activated seat, to its plain title. Best-effort throughout: a
rename failure is suppressed and never fails the seat.

- Entry point: `rotate-lead` -> `LeadRotation` -> `CmuxLeadSeater.stage`.
- State change: cmux titles only.
- Identity: the exact staged `binding_id` and the cell's active lead.
- Replay: every stage call re-derives both labels.
- Proofs: `test_refused_transfer_then_replayed_rotate_lead_relabels_both_panes`
  (`tests/test_lead_rotation.py`: `cells.rotate` raises `RotationBlocked`,
  the recovery restores the incumbent's plain title, the replay reuses
  the staged successor and labels both panes),
  `test_lead_seater_stage_labels_the_staged_pane_and_the_retiring_incumbent`
  (the staged pane is renamed exactly once), and
  `test_lead_seater_stage_reuse_is_a_noop_once_already_promoted`.

## Correction eebec598, packet 1: raised as an operator decision (not shipped as met)

The review asks that `complete` / `lead_rotation.completed` wait for the
successor's own handoff acknowledgement (`handoffs.state == 'acknowledged'`).
On this codebase that read cannot distinguish a successor: `cells.py`
`prepare_takeover` itself calls `HandoffService.acknowledge(...)` with the
incumbent's restated next action *before* the successor is staged, so the
handoff is always `acknowledged` by the time a rotation can complete, and no
successor-side acknowledge entry point exists after takeover. Gating on it
would be a no-op that reads as met.

Consequently `RotationReport.successor_acknowledged` is effectively
always True on a complete report today: it reads a state the takeover
itself writes, not anything the successor did. The field is kept
unchanged (not removed or renamed) pending this decision, and its code
comments now say so.

Options put to the operator:

- (a) add a real successor-acknowledge entry point (the successor's first
  turn acks its restated next action) and gate `complete` on it, with a
  waiting phase `awaiting_successor_ack` and replay convergence;
- (b) gate on an existing successor trace (e.g. its first intake ack);
- (c) keep D3 (derived `successor_acknowledged`, informational) as an
  explicit operator decision, with (a) as a follow-up issue.

The Builder recommends (c) + (a) as a follow-up. This packet is therefore
**not** claimed as met; D3 stands only pending that operator decision.

# INFRA-489 — candidate notes

INFRA-467 residual: `commit_slot_refill` still mints a `work_ready` wake
that the unreconciled-input fence blocks.

## The design question, answered

INFRA-467 narrowed `intent_revision.admit_continuation`'s
unreconciled-input fence so three decision-record wake kinds
(`decision_resolved`, `coordinator_action`, `operator_instruction`)
deliver to a fenced idle seat, on the stated property: *a kind belongs
in `DECISION_RECORD_WAKE_KINDS` iff its wake carries no authority to
start work and names no work*. `LeadTerminalWakes.commit_slot_refill`
(INFRA-313) commits its directive with `kind="work_ready"`
(`lead_wakes.py:1554`, unchanged) — the same kind `commit_work_ready`
uses — which stays outside that set and therefore stays fenced. This
issue asked which of two honest answers to give:

1. **Exempt `work_ready` too**, the way the three decision-record kinds
   are exempt.
2. **Fencing `work_ready` is correct; make `commit_slot_refill` stop
   minting a wake the fence will block**, rather than widen the
   exemption list.

**Answer: (2).** `work_ready` fails the stated property outright — a
slot-refill directive literally names an issue (or packet) and *is* the
authority to launch it (`commit_slot_refill`'s own reason strings say
"launch with packet:<id>" / "graph-selected and unassigned"). Exempting
it would not be a third instance of the same rule; it would need a
*different* rule ("it's fine because it only refills a slot, not because
it carries no start authority"), which is exactly the one-kind-at-a-time
widening the issue says not to do — the AO Reviewer's own comment on
this issue already names the resulting shape as inconsistent ("half the
kinds are now on each side with no stated principle separating them"),
and admitting a fourth kind under a second, ad hoc justification would
make that worse, not better. `admit_continuation`'s own comment already
says `work_ready` "is still held here" for slot-refill directives
specifically (`intent_revision.py:1074`, pre-existing) — this issue is
about the mint side finally agreeing with that sentence, not about
relaxing it.

Given (2), the smallest form is the one this codebase already has for
"refuse to compose an automatic continuation while a native input is
unreconciled": `cli._dispatch_idle_lead` takes exactly this early return
before composing an automatic dispatch (`cli.py:17201`,
`if unreconciled_inputs(database, session_id): return`).
`commit_slot_refill` now takes the identical guard, in the identical
shape, alongside its two existing early-return guards for the same
method (`project_is_paused`, `execution_allowed`) — no new mechanism, no
new table, no new state; one more read of an existing predicate before
an existing set of guards.

### Fewer states, not a new one

A `work_ready` wake minted while the fence is up was never going to be
delivered by minting it — `admit_continuation`'s `WORK_READY` branch
re-checks `unreconciled_inputs` on every admission attempt and holds
every packet whose kind is outside `DECISION_RECORD_WAKE_KINDS`,
unconditionally, regardless of whether the row exists yet. So "mint now,
sit pending, self-heal once the fence lifts" and "mint nothing now, mint
fresh once the fence lifts" reach the seat at the *same* moment — the
daemon tick, the child-stop hook, and the Stop boundary all re-run
`commit_slot_refill` on every pass regardless (`cli.py:5018-5030`,
`cli.py:14926`, `cli.py:15532`), so nothing is lost by not minting eagerly.
What is removed is a `pending` row that exists but can never be admitted
until something else happens — a state with no observer and no exit of
its own, which is one fewer thing `dashboard_sources` / an operator /
future code has to reason about being simultaneously "committed" and
"inert". This mirrors, rather than duplicates, the pattern `cli._dispatch_
idle_lead` already established for the sibling automatic-continuation
path.

### Checked against INFRA-488's shape

INFRA-488 (and the "context worth carrying" section of this issue): a
fence held for a full day, unclearable by the fenced party, because
nothing durable gave the idle seat a turn to run `reconcile_input`
except a human typing. This change does not by itself add a *new*
self-clearing path for `work_ready` — it cannot, without breaking the
property above. What it preserves is exactly INFRA-467's existing
self-clearing paths (a `decision_resolved` / `coordinator_action` /
`operator_instruction` wake, a `CORRECTION_READY` packet, or a human
prompt, any of which grants the turn `reconcile_input` needs), and it
removes a state that was strictly *worse* than "nothing minted yet": a
`pending` row that looks committed but is exactly as unreachable as no
row at all, until one of those same paths fires. Self-clearing capacity
for a *pure* slot-refill event with zero decision-record wakes pending
is unchanged by this issue — that gap is `DECISION_RECORD_WAKE_KINDS`'
own honest boundary, not something this change was asked to close (see
"Deferred" below).

## What was built

### `src/hermes_orchestrator/lead_wakes.py`

* `LeadTerminalWakes.commit_slot_refill` imports
  `intent_revision.unreconciled_inputs` and, immediately after its
  existing `project_is_paused` / `execution_allowed` guards and before
  the (more expensive) graph selection, refuses silently (`return ()`,
  zero writes) when the seat's session has any unreconciled native
  input. Docstring and inline comment updated to name the guard and
  point at `cli._dispatch_idle_lead` as the existing shape this mirrors.

### `src/hermes_orchestrator/intent_revision.py`

* Comment-only: `admit_continuation`'s `WORK_READY` branch already
  documented that slot-refill directives "are still held here"; updated
  to also name that `commit_slot_refill` now refuses to mint one in the
  first place, so the two sides of the fence stay in agreement in the
  same place a future reader would look.

## Tests

Both run through the real production entry point, per
`docs/review-contract.md` (state change in one transaction, refusal
with zero writes, replay/recovery through the same method).

* `tests/test_lead_wakes.py::test_slot_refill_is_held_by_unreconciled_input`
  — the refusal behavior case for `commit_slot_refill` itself: a freed
  slot with a graph-selected packet, a native prompt recorded on the
  seat's session (before the scene's own `Stop`, so the seat reads idle
  apart from the fence — `record_prompt_submitted(..., now=lambda: WAKE_
  NOW)`, `seat_is_idle` also treats a prompt as turn-start evidence and
  this test means to isolate the new guard), asserts `commit_slot_refill`
  returns `()` with **zero** `lead_terminal_wakes` rows and no
  `lead_wake.committed` event (this is the follow-on-lifecycle-transition
  case: a doomed row is no longer written at all, so there is nothing
  left over to prove was never delivered). Then acknowledges the input
  through `ControlOperations.acknowledge` (the same reconciliation
  primitive `test_admit_continuation_unreconciled_fence_lifts_after_
  acknowledge` uses) and asserts the very next sweep mints the expected
  `kind="work_ready"` slot-refill directive — the recovery half: the
  method is not permanently broken by the guard, it defers.
* `tests/test_intent_revision.py::test_admit_continuation_terminal_boundary_kinds_stay_fenced_under_unreconciled_input`
  — the negative-case coverage the AO Reviewer's comment on this issue
  asked for directly: `completed`, `provider_capped` and `blocked`
  (`lead_wakes.WAKE_KINDS`' other turn-boundary signals, alongside the
  already-pinned `handoff_required`) each still `held` under the
  unreconciled-input fence, one `continuation.held_unreconciled` event
  each, row still `pending`. `DECISION_RECORD_WAKE_KINDS` is an ADMITTED
  set; every kind not enumerated in it must stay fenced, and an
  exemption list with no negative cases is how the next kind leaks
  across without anyone noticing — these three previously had no
  fence-specific assertion at all (only `handoff_required` did, in
  `test_admit_continuation_readiness_wakes_deliver_under_unreconciled_
  input`).

Focused run: `uv run pytest tests/test_lead_wakes.py
tests/test_intent_revision.py -q` → **165 passed**. Also ran
`tests/test_slot_refill_end_to_end.py tests/test_host_pressure.py -q`
(other direct callers of `commit_slot_refill`) → **20 passed**,
unaffected by the new guard (none of their scenes carry an unreconciled
native input).

`uv run ruff check` on all four changed files: clean.

## Deferred, not in scope here

* **A pure slot-refill event with zero decision-record wakes pending
  still has no self-clearing exit besides a human.** Stated above under
  "Checked against INFRA-488's shape". Closing this fully would mean
  either inventing a new mechanism (the issue explicitly warns against
  widening the exemption list one kind at a time, and a differently-
  justified admission would be exactly that) or changing what
  `DECISION_RECORD_WAKE_KINDS`' property means — a bigger design change
  than this residual asked for. Worth its own issue if the operator
  wants a stronger guarantee than "the same three exits INFRA-467
  already built."
* **`children.*` receipts staying fenced** and **`dashboard_sources`
  not surfacing a fenced seat to an outside observer** — both already
  named as follow-ups on INFRA-467 and restated on this issue by the AO
  Reviewer; neither is this issue's residual (`work_ready` minting) and
  neither is touched here.
* **Folding a clause into the lead prompt** — not needed for this
  change: because `commit_slot_refill` now mints nothing while fenced,
  there is no new wake shape reaching the lead's pane for the prompt
  contract to react to. (`prompts/claude-lead.md` already carries the
  "a wake under an unreconciled input never jumps the human" clause from
  INFRA-467's correction 000b5367, which continues to cover every wake
  kind that *does* reach the pane, unchanged.)

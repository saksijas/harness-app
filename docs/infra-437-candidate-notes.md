# INFRA-437 candidate notes: stop waking the lead for `children.refill`

Delta step toward INFRA-437 ("durable records instead of conversation").
This is not INFRA-474 (one lead inbox), INFRA-435 or INFRA-438. It removes
the most frequent coordination round trip the harness starts on its own: a
full-context lead turn whose only job is to read a `children.refill` receipt
and acknowledge it.

Measured 2026-09-23 around 08:00Z. All reads were read-only
(`sqlite3 file:...state.db?mode=ro`, plus local transcripts). Nothing wrote
the live state database.

## 1. Which receipt kinds leads confirm by hand, per night

`control_operations`, rows created per UTC day:

| day | children.refill | children.completed | review.settled | merge.activated |
| --- | --- | --- | --- | --- |
| 09-17 | 217 | 69 | 10 | 9 |
| 09-18 | 231 | 68 | 11 | 6 |
| 09-19 | 50 | 41 | 5 | 4 |
| 09-20 | 145 | 63 | 6 | 6 |
| 09-21 | 303 | 49 | 12 | 10 |
| 09-22 | 352 | 95 | 51 | 39 |
| 09-23 (to 07:50Z) | 185 | 19 | 40 | 27 |

`children.refill` is the largest by 3-4x. Over 7 days it also outnumbers every
kind except `lead_input.received`, which INFRA-507 already silenced
(5,050 rows).

## 2. Does it ever change the lead's next action?

A refill is recorded when a background child finishes while the lead is
parked (a `record_turn_stop` continuation is waiting) and siblings are still
running. It carries four things. Each one already reaches the lead some
other way:

| refill field | how the lead gets it without the wake |
| --- | --- |
| "child X finished" | Claude Code's own background-task notification (`<task-notification><task-id>X`) starts a turn in the parked lead. The harness already journals these as `lead_prompt.child_notification`. |
| `completed` / `outstanding` counts | `work-context` → `capacity.work_slices` (`active`/`available`) and `active_packets` |
| `selected` (graph selection for the freed slot, INFRA-313) | the `slot-refill:` `HERMES_WORK_READY` directive (`LeadTerminalWakes.commit_slot_refill`), plus `work-context` `dispatch` / `released_packets` |
| `hold` (host pressure, INFRA-477) | `subagent-gate` refuses the launch with the reason; **new:** `work-context` → `capacity.new_children_hold` |

The evidence that the notification is the one that actually moves the lead:

* **Same child, same moment.** Of 1,498 refills since 09-16, 1,224 (81.7%)
  have a journaled `lead_prompt.child_notification` for the same session and
  the same child id within -60 s to +5 min. From transcript enqueue times
  (two seats, 294 refills), the median gap is about 3 s after the refill, and
  the ac4a55a8 seat has 78 of 78 within 60 s. The journal is a lower bound,
  because it only covers transcripts the evidence scanner reads.
* **The lead says so.** Transcript, 2026-09-23T04:55Z, after two refill
  wakes: "These are two refill notices for the children that already
  finished... I've already filled both slots, so I'm just confirming them."
* **Refill turns rarely launch anything.** Turns started only by refill
  channel events, across both transcripts: 40 turns (26 with no selection,
  9 with a hold, 5 with a selection). They made 160 API calls, read
  55.5M cache tokens (about 1.39M and 4 calls per turn), and launched a
  child in 9 of 40. Those launches follow the notification the lead had
  already received.

### Why the selection was not reaching the lead as a directive

INFRA-313 built exactly the right wake for "a slot freed and the graph
selected X": the `slot-refill:` WORK_READY directive. The child-stop hook's
immediate `_replenish` commits it, but only for an **idle** seat
(`seat_is_idle`: a Stop newer than the latest turn-start evidence). The
refill's own channel event is published by the hub nudge just before that
sweep runs. The event counts as turn-start evidence, so the parked seat
reads busy and the directive is skipped. Live evidence: only 2 `slot-refill:`
wakes were ever committed (both on 09-20). Since 09-21, 397 refills
carried a selection, and 244 of them were recorded while the seat was idle
by Stop ordering (counting channel events and prompts as turn starts). Once
the refill is not published, the seat stays idle and the directive commits
in the same hook. The new CLI hub test
shows it is the first and only channel event.

## 3. The change

* `control_operations.py`: new `NATIVELY_NOTIFIED_CONTROL_KINDS =
  {"children.refill"}`, folded into `SILENT_MAINTENANCE_CONTROL_KINDS`.
  This is the existing INFRA-201 mechanism. It makes no other change:
  - `ChannelHub.publish_pending` and the seat announce never derive or route
    an event for it (`NOT_CHANNEL_DELIVERED_CONTROL_KINDS`).
  - `LeadIntakePoll.next_offer` never offers it.
  - The Stop hook (`intake-poll`) settles it through
    `settle_maintenance_for_session`. This is the same exact-session
    `acknowledge` and the same `control_operation.acknowledged` event as
    before. The row, its dedup key and its `result_json` (including
    `selected`/`hold`) are unchanged and still durable.
  `children.completed` (the last child, which reactivates the continuation),
  corrections, assignments, instructions and human input all stay
  lead-actionable. `is_maintenance_kind` still means transport churn only.
* `work_context.py` + `cli.py` (`work-context`): optional `pressure_hold`
  resolver, reported as `capacity.new_children_hold`. It reads the same
  value `subagent-gate` reads (`_read_host_pressure_for(...).held`). A
  resolver that raises reports `None`, matching the gate. The key is absent
  when no resolver is passed, so library callers keep the same shape.
* `project_decommission.py`: a published silent refill does not block
  decommission. A still-running child is caught by the `lead_children`
  check.
* Docstrings in `lead_children.py` / `lead_wakes.py` now say the directive
  is the wake.

**How the lead learns a slot freed:** from its own background-task
notification, which is the turn it already takes. If the graph has
something for that slot, the `slot-refill:` WORK_READY directive names the
exact `packet:<id>` / issue to launch. Its dedup, stale supersede and
pressure hold are unchanged from INFRA-313/477. At any time, `work-context`
shows capacity, the dispatch selection and the hold.

## 4. Review contract, per changed operation

| operation (entry point) | state change | cases tested |
| --- | --- | --- |
| hub publish (`ChannelHub.publish_pending`) | none for a refill; `children.completed` unchanged | normal (refill not published, completed is): `test_channel_hub::test_children_refill_is_never_published_but_completed_is`; replay (second sweep publishes nothing): same test + CLI test |
| `child-stop` hook → refill + immediate `commit_slot_refill` | refill row `published`; one `slot-refill:` wake committed at once | normal, via the real hook and a real hub: `test_cli::test_child_stop_refill_channel_selection_and_stop_boundary_directive` (first event is `HERMES_WORK_READY`); replay (second Stop, extra sweep): same test, still exactly one directive |
| Stop hook `intake-poll` → `settle_maintenance_for_session` | refill `published → acknowledged`, one `control_operation.acknowledged` event | normal + replay: `test_cli::test_child_stop_refill_is_settled_silently_with_an_active_hub`; hub-less fallback path: `test_child_stop_slot_refill_names_the_parked_packet_end_to_end` (unchanged, still passes) |
| `LeadIntakePoll.next_offer` | refill never offered; a cancelled-work completion is still superseded | `test_intent_continuity::test_cancellation_stops_future_work_without_undoing_completed_effects` (assertion updated) |
| `work-context` | read-only | normal at green (`None`) and at kernel critical (the gate's reason): `test_cli::test_work_context_reports_the_gate_s_new_children_hold` |

Skipped: *stale input* and *interrupted external action*. No changed
operation compares a revision or performs an external effect. *Competing
mutation*: settlement is the existing exact-session `acknowledge` CAS. A
legacy channel ACK racing the Stop settle is decided by that CAS (one wins).
*Follow-on lifecycle*: INFRA-340's stale-continuation summary still
supersedes a published refill together with its sibling `children.completed`
(`test_a_children_refill_op_superseded_then_replayed_sends_nothing`, still
green). Decommission ignores it (above).

Existing-pattern search (review contract §5): no new mechanism. This reuses
INFRA-201's silent set, the INFRA-313 directive and INFRA-477's hold read.

**Activation transition.** Refill rows that are already `published` stop
being published or offered, and the next Stop settles them. A refill
channel event already `pending`/`published` before activation can still be
delivered once by a registration replay. That is a one-time drain, and
`_control_packet_summary` keeps its refill branch for it.

## 5. Estimate

Cleanest channel-delivered seat, ac4a55a8, strict last 24 h: turns started
only by refill events were **27 turns, 124 of 589 API calls (21%) and 43.4M
of 206.7M cache reads (21%)**. Across the fleet, refills reaching a lead ran
at about 70 acknowledgements/day on 09-19..09-22 while channel delivery was
mostly down (Stop-hook offers). On 09-23, with the channel working, 73 of 185
refills were channel-published by 07:50Z (about 220/day). At the measured
~1.39M cache reads and ~4 calls per refill-only turn, that is roughly
**100M-300M cache reads and 300-900 lead API calls per day**. There is no
extra cost where a selection exists: the directive replaces the refill wake
one for one, and it names the packet so the lead does not have to query
for it.

Falsifiable after activation (read-only queries):

* `channel_events` rows whose `packet_id` is a `children.refill` operation,
  created after activation: expect 0.
* `lead_terminal_wakes` with `turn_key LIKE 'slot-refill:%'` per day: expect
  it to rise from ~0 toward the number of refills carrying `selected`.
* `control_operations` refills: expect `acknowledged` by the Stop hook with
  no lead turn. `token-cost.py` lead calls/day should fall by about the
  refill-turn share.

Tests: `tests/test_control_operations.py tests/test_channel_hub.py
tests/test_host_pressure.py tests/test_lead_children.py
tests/test_baseline_scorecard.py tests/test_work_context.py` 505 passed;
`tests/test_intent_continuity.py` 3 passed / 7 failed, identical to the base
d68b6d97 (all 7 signatures pre-existing: `slot_limit(s)` TypeErrors and
WORK_READY/ASSIGNMENT drift); `tests/test_cli.py` 793 passed / 2 failed,
both pre-existing on base (`test_orchestrator_workspace_ensure_reconciles_a_
title_only_suffix_change`, `test_candidate_ready_still_refuses_a_genuine_
mismatch_after_partial_settlement`); lead_intake / lead_wakes / orientation /
slot_refill_end_to_end / execution_occupancy / project_decommission* 321
passed.

## 6. Remaining steps for INFRA-437

1. **INFRA-474 (merged, 609a4c16): done by construction, pinned by a
   test.** `lead_inbox.pending_push_entries` / `pending_push_counts_by_
   session` (the one query `publish_pending`'s unified loop drives from)
   filters its control-operation arm on
   `NOT_CHANNEL_DELIVERED_CONTROL_KINDS` = silent | seat-originated, so
   `children.refill` is excluded through the same silent set with no
   extra code. `tests/test_lead_inbox.py::test_children_refill_is_
   excluded_but_its_completed_sibling_is_included` pins it: a published
   refill is not pending-push (entries, per-session entries, counts),
   while its `children.completed` sibling is. The two
   `lead_intake.py` query sets 474 left as follow-ups (`next_offer`,
   `LeadIntakeRouter.tick`) already use the silent / never-delivered
   sets, so a merge of those into the inbox keeps the exclusion.
2. `children.completed` (50-95/day) is the last child's completion, and it
   also arrives with a native notification. It reactivates the INFRA-195
   continuation, so it stays visible here. Next, measure whether any
   reactivation reached a lead that got no notification (restart, lost
   process) before demoting it.
3. `review.settled` / `merge.activated` (10-90/day combined, rising) are
   already durable in `work-context.terminal_outcomes` and need semantic
   consumption. A candidate step: deliver them at the next Stop boundary or
   next assignment instead of as a wake of their own. This needs a decision
   on who must act on a merge that has not activated yet.
4. The issue's main target is still open: lead status to the Coordinator as
   a durable record read on demand (a status artifact or `work-context`
   summary) instead of a pane message. This step only removes
   harness-initiated lead wakes.
5. After the pending-event drain, delete the refill branch of
   `channel_hub._control_packet_summary` and its two unit assertions.

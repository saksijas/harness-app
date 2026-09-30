# INFRA-313 slice A: the slot-refill directive

Return rework to graph selection and refill Builder capacity -- slice A
names, durably and without coordinator prompting, the graph-selected
work for every Builder slot that frees.

## The gap (origin/main e77e15d)

When a child execution ends and frees a Builder slot, the runtime
produced three durable signals and zero directives:

* `LeadChildTracker.child_completed` recorded a `children.refill`
  control operation (facts only: child, execution, counts, revision)
  and only while the lead was durably waiting.
* `LeadTerminalWakes.commit_work_ready` woke the seat for **queued
  issues** only (`project_driver.replenishment_targets`, narrowed by
  `work_ready_graph_eligibility`).
* `LeadTerminalWakes.commit_packets_released` woke the seat only for a
  planned packet whose **last dependency was just accepted**.

A planned, dependency-free packet that `project_work_graph.build_graph`
had parked `child slots exhausted (n/limit)` got nothing when a slot
freed. The lead had to guess from `work-context`.

## The contract

### `LeadTerminalWakes.commit_slot_refill(project_key, *, slot_limit, freed_by=None) -> tuple[TerminalWake, ...]`

Entry point beside `commit_packets_released`, run from the same three
sites:

1. the child-stop hook's immediate `_replenish` (`cli._child_event`),
   `freed_by=<settled child id>`;
2. the daemon `_maintenance` per-project sweep, `freed_by="daemon
   tick"`;
3. the Stop-hook boundary (`cli._sweep_slot_refill`, beside
   `_sweep_released_packets`), `freed_by="stop boundary"`.

`slot_limit` is the ONE configured limit each site already resolves
(`configured_slot_limit` / `resolve_slot_limit`), threaded into the
graph exactly like `commit_work_ready`.

Preconditions, checked in order, each silent (`()`):

* an ACTIVE `development` cell exists for the project;
* its seat is idle by `seat_is_idle` (a Stop newer than the last
  turn-starting input -- an assignment acknowledgement or a
  published/acked channel event);
* the project is not durably paused (`project_is_paused`);
* execution is not held by a system wind-down (`execution_allowed`).

Selection: one `scheduler.graph_snapshot` (the same
`build_graph`/`select_dispatch` every dispatch owner re-proves). For
each node in `selection.selected` whose execution is

* `packet:<id>` backed by one of THIS cell's `planned`
  `subagent_packets` rows, or
* `issue:<id>` with no live `lead_assignments` row (`published` /
  `acknowledged`) in the project,

one `work_ready` wake is committed:

```
turn_key   = "slot-refill:<node id>#<fingerprint[:12]>"
issue_id   = the packet's issue (or the issue itself)
reason     = "slot freed by <freed_by>: <node title> selected for issue
              <issue>; launch with packet:<packet id>"
             | "slot freed by <freed_by>: issue <issue> graph-selected
              and unassigned"
kind       = "work_ready"; intent_revision = NULL (unstamped: admitted
             as "deliver" by admit_continuation)
```

The fingerprint (`lead_wakes.slot_refill_selection`) digests the
selected node ids, every other planned packet of the cell with the
reason it is not selected (graph `parked_reason` or the
`select_dispatch` skip reason), and the session's newest
`lead_children.completed_at`. It is a pure function of durable rows.

State change: the wake insert is one statement with `ON CONFLICT DO
NOTHING` on the unique `(project_key, cell_id, session_id, turn_key,
kind)` index (migration 0023) plus one `lead_wake.committed` event in
the same transaction; the in-process signal (hub nudge) runs only after
commit.

Replay: an unchanged graph and no newer completion recompute the same
fingerprint, so a replayed sweep from any site -- including after the
database is closed and reopened -- inserts nothing and journals
nothing.

Competing mutation: two concurrent sweeps race on the atomic insert;
exactly one inserts, the other returns `()`. While a directive for a
target is still undelivered (`pending` / `signaled`), a further
completion (new fingerprint) mints NO second row for it
(`_slot_refill_in_flight`: the same node under any fingerprint, the
`packet-ready:<id>` row for the same packet, or a `work-ready:` row
whose runnable set names the same issue). Once delivered, the next
freed slot mints exactly one fresh directive -- each freed slot is
filled, a delivered-and-ignored directive is not the last word.

Stale: an undelivered slot-refill wake whose node is no longer selected
(the packet was reserved through `subagent-gate` before delivery,
accepted, or re-parked because another launch took the slot) is
CAS-superseded (`state='superseded'`, one `continuation.stale_superseded`
event, aggregate `lead_terminal_wake`) by the next sweep;
`lead_intake.tick`'s existing repair then retires its delivery row and
`ChannelHub.publish_pending` never publishes it. The lead is never told
to launch the same packet twice.

Typed refusal: a decommissioned project raises `ValueError` before any
write (the shared `_commit_reporting_insert` guard). A packet planned by
another cell, a covered issue, a busy seat, a pause, or a hold are all
silent, zero-write outcomes.

### The `children.refill` receipt

`child_completed` now computes `slot_refill_selection` on ITS OWN
connection, after the execution CAS (so the graph already counts one
worker fewer), under the configured limit (`LeadChildTracker(...,
slot_limit=<resolver>)`, wired from the hook's settings; an unwired
tracker resolves the contract bound through `slot_limit_for`). When
something is selected the result gains

```
"selected": [{"node_id": "packet:<id>", "packet_id": "<id>",
              "issue_id": "<issue>"}, ...]
```

Absent (never an empty list) when nothing is selected. A selection read
that fails degrades to the pre-313 shape and never rolls back the
settlement.

`channel_hub.control_packet_summary` renders it on the wire:
`children.refill: 1 complete, 1 outstanding; selected packet:<id>`
(an issue target renders `issue:<id>`). `baseline_scorecard` classifies
a refill carrying a non-empty `selected` as actionable
(`_control_operation_actionable`); one without stays housekeeping.

## Why the Stop boundary is the guarantee with a live hub

The refill receipt is published on the session channel the moment the
hook nudges the hub, and a published channel event is turn-start
evidence for `seat_is_idle`. The hook's immediate sweep therefore races
the hub: if it wins, the wake is minted (and nudged onto the channel)
right away; if the hub wins, the seat reads busy and the sweep is
silent. Either way the lead was woken (the receipt names the
selection), and the Stop boundary that follows -- whose own
`lead_turn.stopped` record is newer than the publication -- mints or
dedups the one directive. The composition test asserts the invariant
across both outcomes.

## Proof (all through production entry points, real `Database`)

* `tests/test_lead_wakes.py::test_slot_refill_*` (10 cases: normal,
  replay incl. reopen, busy seat, pause/hold, decommissioned refusal,
  stale supersede, in-flight/fresh-mint/replay sequence, other cell's
  packet, unassigned vs covered issue, packet-ready overlap).
* `tests/test_lead_children.py::test_a_refill_carries_the_graph_selection_for_the_freed_slot`,
  `::test_a_refill_with_nothing_selected_keeps_the_pre_313_shape`.
* `tests/test_cli.py::test_child_stop_slot_refill_names_the_parked_packet_end_to_end`
  (hub-less: `child-start` x2, Stop, `child-stop` -> receipt + wake,
  fallback offer + `intake-ack` reason names `packet:<id>`,
  `subagent-gate` reserves, `child-start` pairs by `tool_use_id`,
  `active_workers == 2`, second `child-stop` mints nothing),
  `::test_child_stop_slot_refill_is_held_for_a_paused_project`,
  `::test_child_stop_refill_channel_selection_and_stop_boundary_directive`
  (real `ChannelHub`), `::test_daemon_maintenance_slot_refill_mints_once_and_never_on_replay`.
* `tests/test_channel_hub.py::test_control_packet_summary_names_a_refill_selection`.
* `tests/test_baseline_scorecard.py::test_a_refill_carrying_a_selection_is_actionable`.

## Out of scope (slice B and follow-ups)

* Slice B: a reviewer return (`return_corrections_to_lead`) still maps
  to graph state `running`, never eligible -- the rework packet
  `rework:<correction_id>` that would make it graph-visible is slice B.
* The `HERMES_WORK_READY` channel event carries `issue_id` only; the
  packet marker lives in the durable wake `reason` (rendered by the
  fallback `intake-ack` confirmation). A `detail` field for
  `WORK_READY` events would let the channel path name the packet
  directly (`channel_hub._issue_id` region, outside this slice).
* INFRA-371 is rewriting `scheduler.py` / `project_work_graph.py` /
  `subagent_packets.py`; this slice imports `graph_snapshot` by name
  only and depends on `select_dispatch`'s selection contract (packets
  then issues, one shared worker headroom) and the
  `child slots exhausted (n/limit)` park.

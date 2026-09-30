# INFRA-410 candidate notes: a durable project pause, distinct from idle

Per `docs/review-contract.md` §1/§2/§5: what this candidate changed,
what it reused, what it deliberately did not do.

## What was reused, not added

* **Migration `0064_project_pauses`.** No migration and no new column
  in this candidate. A row in `project_pauses` exists iff the project
  is paused; `reason`, `actor` and `paused_at` were already there.
* **The `pause` / `resume` hermes-command intents** (INFRA-234,
  `hermes_tools.PauseCommand` / `ResumeCommand`). Setting and clearing
  the hold is still exactly those two identity-free commands, on both
  the CLI and the remote console. No new CLI subcommand.
* **`ProjectPause.describe()`** is the ONE sentence every read surface
  prints: `paused (<reason>, requested by <actor> at <paused_at>)`.
  `work-graph show` (JSON and human), the graph's `wait_reason`, a
  parked node's `parked_reason`, `work-context`'s `wait_reason`, the
  dashboard's idle note, Graph topology row and Batch panel all render
  that same string, so no two surfaces can phrase one durable row
  differently.

## Per-operation contract

### Set: the `pause` intent

* **Entry point.** `cli.main hermes-command '{"intent":"pause",...}'`
  (`cli.pause_project`) and the console's `_pause_handler`
  (`remote/serve.py`). Both call `ProjectPauses.pause`.
* **State change.** One `project_pauses` row plus one `project.paused`
  event, in one transaction. Nothing else.
* **Identity.** `project_key` (the table's primary key). Never a
  timestamp, never "the newest row".
* **Replay.** `pause_in` returns the existing row untouched: no second
  row, no second event, no rewritten reason/actor/timestamp. Pinned by
  a whole-row + `events` count + table count read on a FRESH connection
  (`tests/test_cli.py::test_a_paused_project_reads_as_paused_across_every_cli_surface`).
* **Refusal.** The project must still be configured (`_configured_project`).
  Zero writes on refusal.
* **Requester (new).** `PauseCommand.requested_by` is an OPTIONAL
  bounded printable token (`RequesterRef`, ≤64 chars) written into the
  existing `actor` column. Omitted, each surface keeps the requester it
  has always recorded: `operator` for the CLI intent,
  `remote-operator` for the console.

### Clear: the `resume` intent

* **Entry point.** The same two surfaces, `ProjectPauses.resume`.
* **State change.** Deletes the row and journals `project.resumed`, in
  one transaction.
* **Replay.** A project that is not paused returns
  `{"paused": false}` and writes nothing. This is not a refusal.
* **No configuration gate (changed).** `resume` is deliberately NOT
  gated on the project still being configured. The gate made a renamed
  or removed project key a fail-closed state with no supported clearing
  command, and the row now holds the whole work graph, not just the
  planner. `pause` keeps the gate. Pinned by
  `tests/test_cli.py::test_resume_clears_the_pause_of_a_project_no_longer_configured`.

### The reads

All pure; none of them writes, and none opens a transaction of its own.

* `project_pauses.read_pause(reader, project_key)` — one row, on the
  CALLER's connection/snapshot, so a graph built inside a savepoint
  reads the pause at exactly its own cut.
* `project_work_graph.build_graph` reads it first and, at the assembly
  boundary, clears `dispatch_eligible` on every node and fills
  `parked_reason` only where a node had none of its own. Terminal and
  RUNNING nodes keep their reason and their state: work in flight runs
  through a pause.
* `scheduler._dispatch_wait_reason`, `work_graph_cli.render_show`,
  `dashboard_sources.TaskProvider.idle_notes`,
  `dashboard_render._graph_topology_row`,
  `project_driver.batch_status`, `work_context`.

## Behavior changes

1. A paused project's graph selects nothing; every non-terminal,
   non-running node reports the pause as its parked reason.
2. `work-graph show` names the pause first, above the node listing.
3. The dashboard's idle note, Graph topology row and Batch panel all
   name the pause. The Batch panel no longer says
   `next replenish:<issue>` or `idle:no_admitted_work` for a paused
   project; it says the pause, with `blocker="project_paused"`.
4. `work-context`'s `wait_reason` reports the pause ahead of every
   capacity and resource cause. A wind-down for usage limits is exactly
   when there is no fresh non-red resource sample and the worker limit
   is reached, so the previous ordering told a paused seat "resource
   ceiling refuses admission" and never the operator's own hold.
5. A pause can name its requester (see above).

### Accepted: an in-flight correction's rework packet reports as parked

A pending correction whose rework packet is still `planned` now reads
as PARKED by the pause, so `work-context` reports
`rework packet rework:<id> (correction <id>) is parked: paused (...)`
instead of calling the correction actionable.

This is accepted deliberately, and it is a REPORTING change only:
`packet_admission._dispatch_refusal` already refused every packet of a
paused project with a typed `project_paused: <reason>` and zero writes,
before this graph existed, so what an agent is told when it actually
tries to dispatch is unchanged. A pause is an operator wind-down of the
WHOLE project, not of new admission only, so holding an in-flight
correction's next packet is the intended reading. Resume is the entire
recovery: the same planned packet is dispatch-eligible and selected
again with no replan, no re-delivery and no other operator action.
Pinned by
`tests/test_work_context.py::test_a_pause_parks_an_in_flight_corrections_rework_packet_until_resume`.

## Explicitly deferred (review-contract §5)

* **Six sites still inline the same `project_pauses` SELECT**, each with
  its own wording: `intent_revision.py`, `packet_admission.py`,
  `work_context.py` (the `intent.pause` projection),
  `graph_same_scope.py`, `assignment_supersede.py`, `codex_merger.py`.
  Checked for semantic disagreement with the graph: there is none —
  every one reads the same single row and refuses on it, and in
  `packet_admission` the pause check runs BEFORE `build_graph`, so the
  typed refusal stays `project_paused: <reason>` rather than degrading
  to a generic "not dispatch eligible". This is duplicated SQL, not a
  defect, and pointing all six at `read_pause` is a pure deletion that
  belongs in its own round. The "one wording" claim holds inside the
  graph and its read surfaces, not across those six refusals.
* **No structured pause field on the browser projection.**
  `remote/views.py`'s `ProjectProjectionView` carries the pause only as
  a substring of `graph_wait_reason`, so a browser consumer that wants
  it structurally must string-match. `DashboardView.project_pauses`
  (from `ProjectPauses.active()`) already exposes the rows separately,
  which covers the console in practice.
  `DatabaseProjectionSource` itself was NOT changed by this candidate.
* **The two pause surfaces still disagree about the configuration
  gate.** `cli.pause_project` keeps `_configured_project`;
  `remote/serve._pause_handler` never had it, so a typo'd project key
  is refused on the CLI and durably "pauses" a project that does not
  exist from the console. Deliberately left alone in both directions:
  the row is visible (`DashboardView.project_pauses`) and, since
  `resume` lost its own gate, always liftable — while deleting the
  CLI's gate would let a typo'd pause succeed silently and leave an
  operator believing a project is wound down when it is not, which is
  strictly worse than a refusal that costs nothing. A gate on the
  console handler is the repair, in its own round.

## Second critique (9621a881): what was corrected

* **Photon's one-reply `summary` read a paused project as ordinary
  idle** — the surface the acceptance names. The delta had made only
  the blockers DETAIL pause-aware (transitively, through
  `batch_status`), so the summary differed from an idle project's by
  exactly `eligible=1 -> eligible=0` — what a capacity- or
  dependency-blocked project shows — while the blockers line stayed
  byte-identical at `N blocked/paused`, whose literal "paused" counts
  blocked/paused ISSUE states and so actively read as "no pause".
  `photon_status._core_blockers` now answers with `read_pause` +
  `ProjectPause.describe()` (one read of the same row, on the caller's
  connection, no new state), and `_core_work` says `graph paused`
  rather than the `eligible=0` an ordinary capacity block prints.
* **Two constraints that module asserts, both kept.** The summary must
  fit `REPLY_MAX_LENGTH` (300) without relying on the gateway's
  truncation — which drops whole TRAILING lines, i.e. the pause itself
  — so `_pause_core` compacts only `describe()`'s fields: the timestamp
  to its time of day like every other core line, and the unbounded
  free-text `reason` elided (via the module's own `_short`) to whatever
  the bounded line can still spend, so the requester always survives.
  And no reply may carry a run of 10+ digits: `reason` is this module's
  first operator-authored free text, and it reaches the blockers
  detail's `next_action` and the graph's `wait_reason` as well, so all
  three render through `_masked`.
* **A pause no longer blanks a pending operator decision.**
  `batch_status` overwrote `blocker` unconditionally; answering a
  pending decision is an obligation that survives the pause (it is what
  makes the project dispatchable again on resume), so the pause takes
  `next_action` and `blocker` falls back to `project_paused` only when
  nothing else is owed.
* **`resume` names its requester.** `ResumeCommand` gains the same
  optional `requested_by` as `PauseCommand`, threaded to both clear
  sites, so the `project.resumed` event can say who lifted a hold the
  Coordinator raised. Defaults unchanged when it is absent.

## Independent critique of `d86fab97`: what it changed

- **MAJOR-1, an innocuous pause reason blanked every Photon reply.** The
  gateway's `_screen_and_truncate` (`remote/photon.py:424-438`) screens
  the WHOLE reply against `FORBIDDEN_VALUE_TERMS` and replaces all of it
  on any hit; `--reason "rotating the credential"` therefore returned
  `redaction_failure` for `status` and `detail` for the whole duration
  of the pause. Change: the same screen now runs per FIELD inside
  `_masked` (`remote/photon_status.py:113-133`) -- the one funnel every
  free-text field here already passes through (the pause reason and
  actor via `_screened`, plus `next_action`, `blocker` and the graph's
  `wait=`), so a screened field renders as `withheld` and the reply
  still states the pause, and in the summary its requester and instant.
  The gateway's whole-reply guard is untouched and still runs. Test:
  `tests/remote/test_photon_status.py::
  test_a_pause_reason_with_a_forbidden_term_does_not_blank_the_reply`
  puts the real reply through the real `_screen_and_truncate`; seen
  failing first with `code == 'redaction_failure'`.
- **DOC-UNTRUE-1, "only ids, states, counts, and timestamps are ever
  rendered".** Change: the module docstring
  (`remote/photon_status.py:26-33`) names the one free-text field and
  the three guards that bound it.
- **MINOR-2, `_pause_core` could exceed its own budget.** Reproduced:
  a 200-character actor with an unparseable `paused_at` composed 80
  characters against `_PAUSE_CORE_MAX` 72. Change: the composed line is
  clamped (`remote/photon_status.py:163-169`). Test:
  `test_the_pause_sentence_never_exceeds_its_budget`.
- **MINOR-3, a resume named the pauser.** Change: both handlers
  (`cli.py:9262-9270`, `remote/serve.py:254-262`) carry `resumed_by`
  beside the lifted row's `actor`. Tests: the two existing
  requester-named tests, seen failing with `KeyError: 'resumed_by'`.
- **MINOR-1, the pause is read two or three times per render.** NOT
  fixed, and not a few lines: `_core_work` and `_core_blockers` could
  take the pause from `summary`/`detail` beside `moment` (threading it
  through `_section_core`/`_section_detail`), but the blockers DETAIL
  reads it a third time inside `project_driver.batch_status`
  (`project_driver.py:371`), which serves the console too and cannot
  take a caller's pause without a signature change there. A partial
  fix would leave the inconsistency it exists to remove. The race is
  read-only, has no durable effect, and the reply is re-requested
  cheaply.
- **Head was 2 commits behind `origin/main`.** Change: merged
  `origin/main` (`0ec82b5f`), no conflicts.

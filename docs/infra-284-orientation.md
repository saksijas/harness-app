# INFRA-284: compact agent/CLI orientation

September 14 consolidated scope ("Sequencing"): a compact agent/CLI
orientation read model ships first, on durable projections that
already exist, behind the SAME caller authentication `work-context`
already enforces (see "Caller authentication" below — possession of a
session id is never authority). `hermes_orchestrator.orientation`
implements exactly ONE such read model — one shared revision, one
durable change cursor, and a budget-bounded compact body — built
entirely from readers that already exist:

- `hermes_orchestrator.work_context.work_context()` (INFRA-245/252/
  327/330/340) — identity, live assignments, pending corrections, and
  the `intent` block (directive revision and provenance).
- `hermes_orchestrator.scheduler.graph_snapshot()` /
  `selected_issue_ids()` / `_issue_parked_reason()` — the durable work
  graph's `as_of` and, per assignment, the SAME `parked_reason`
  `work_context`'s own `ready_backlog`/`graph_parked` keys already
  compute.
- `events.sequence` (read directly, the same way
  `graph_lifecycle.tick` reads its own repair watermark) and
  `hermes_orchestrator.events.EventStore` — the durable cursor and the
  `since_cursor` delta read.
- `hermes_orchestrator.control_operations.ControlOperations
  .pending_for_session()` — this session's published control
  operations (reported as id + kind only).

No new table, no new readiness model, and no second lifecycle writer
was added. `orientation()` opens no write transaction and mutates
nothing.

## Caller authentication

Possession of a session id is **never** authority. `cli.py` has ONE
caller-resolution boundary, `_resolve_authenticated_seat(...)`, and
**both** `work-context` and `orientation` go through it, so their
identity guarantees cannot drift:

1. the invoking seat is resolved from cwd/workspace/surface evidence
   (`lead_children.bound_seat_at`) — if none resolves, the request is
   refused;
2. the supplied raw session is canonicalized (`_canonical_session`) and
   must equal that bound seat's session, otherwise it is refused — a
   caller can never read another live seat's context by naming its
   valid session UUID;
3. the one exception is a **live provisional handoff permit**
   (`handoff_permits.live_permit_for_replacement`) looked up by the RAW
   supplied session and naming exactly the bound incumbent (or, when no
   seat resolves, whose leased worktree IS the invoking cwd). A stale,
   consumed, revoked, foreign-cell or absent permit grants nothing.

The boundary returns the authenticated session id **and that seat's own
`cell_id`**, which is carried verbatim into `orientation()` and from
there into `work_context(database, session_id, cell_id=...)` and every
supplementary read (pending operations are narrowed to that cell;
delta scoping and the candidate-sha read use that cell's own project
and issues). A session that maps to more than one active cell therefore
fails closed instead of selecting either one, and cross-seat access is
refused with no context exposed.

## Entry points

- `orientation(database, *, session_id, cell_id, now,
  budget_tokens=1500, since_cursor=None, evidence=()) -> Orientation`
  (`src/hermes_orchestrator/orientation.py`). `cell_id` is REQUIRED and
  is the caller's already-authenticated seat identity. Raises
  `SessionUnbound` when `session_id` is not bound to that exact cell.
  Library composition may stay read-only, but a library caller must
  supply an authenticated cell — it cannot be derived from a session id.
- `hermes-orchestrator orientation --session <id> [--json]
  [--since-cursor N] [--budget-tokens N] [--evidence KEY ...]`
  (wired in `cli.py` next to `work-context`, handler `_orientation`).
  `--session` (or a hook-style JSON payload's `session_id`/`cwd` on
  stdin, exactly as `work-context` reads its own) is validated through
  `_resolve_authenticated_seat` — identically to `work-context`, with
  identical refusals. `--json` prints the full body; without it, a
  short human-readable summary line is printed instead
  (`render_orientation_text`).

## One read snapshot

Every dependency read runs inside a single
`Database.read_snapshot()` (`src/hermes_orchestrator/db.py`): a
DEFERRED `BEGIN` plus one cheap `SELECT` that pins the WAL read mark,
always ending in `ROLLBACK`. It is deliberately NOT
`Database.transaction()`'s `BEGIN IMMEDIATE` — no writer lock is taken
and concurrent writers are never blocked — and it refuses to nest
inside an already-open transaction (whose owner's boundary its own
`ROLLBACK` would otherwise discard).

`work_context()`, the `MAX(events.sequence)` cursor, the graph snapshot
(its own `SAVEPOINT` composes inside), `EventStore.list_after`, the
control-operations read and the worktree-lease read therefore all
describe the SAME committed cut. Consequences the tests assert:

- a response is wholly old or wholly new — never an advanced cursor
  paired with stale body state, so advancing a stored cursor can never
  skip a body change;
- an event committed after the snapshot is established is absent from
  the body, from `delta`, and from both cursor fields, and appears on
  the next call;
- `since_cursor < sequence <= cursor` holds for every returned delta
  entry — filtered, and re-checked as an explicit invariant.

## Fields

- `revision` — `{"cursor", "graph_as_of", "seat_revision"}`: the
  newest `events.sequence` at read time, the graph snapshot's own
  `as_of`, and `work_context(...)["intent"]["seat_revision"]`. A
  top-level `cursor` convenience key always mirrors
  `revision["cursor"]`.
- `directive` — a narrow, VERBATIM slice of `work_context`'s `intent`
  block: `seat_revision`, `latest_human_input`, `pause`,
  `project_paused`, `continuation_fenced`. Never reinterpreted.
- `identity` — `session_id`, `canonical_session_id`, `cell_id`,
  `project_key`, `profile_alias`, `roles` (from `work_context`;
  `roles` is `None` here since `orientation()` does not accept a
  role-bindings configuration).
- `work` — per assignment: `issue_id`, `state`, `branch`,
  `lease_state` (from `work_context`'s own `assignments[i].worktree`),
  and `submitted_candidate_sha` (the newest `worktree_leases` row for
  that issue — the exact read
  `intent_revision.stale_continuations()` already performs per issue,
  reused verbatim). Plus `pending_corrections` (`count` + `ids`,
  project-wide, from `work_context`) and `pending_operations`
  (this session's published control operations, id + kind only, from
  `ControlOperations.pending_for_session()`).
- `eligibility` — `selected_node_ids` (`scheduler.graph_snapshot()`'s
  own dispatch selection) and, per assignment, `parked_reason` (`None`
  when the issue is graph-selected, else the graph's own recorded
  reason via `_issue_parked_reason`). A currently-`running` assignment
  carries no distinct "why not selected" reason in the underlying
  graph (`parked_reason` is `None` on a running node) and so reports
  the scheduler's own generic fallback string — this module does not
  invent a better reason; it reports exactly what the shared graph
  reader says.
- `evidence` — ONLY the `--evidence` keys explicitly requested,
  pulled from the matching `work_context` section (`dispatch`,
  `handoff`, `packets` → `{released_packets, active_packets}`,
  `terminal_outcomes`, `channel`, `system`, `ready_backlog`). Never
  included by default; an unrecognized key reports `None` and adds an
  `unknowns` entry (`"evidence_key_unrecognized"`).
- `unknowns` — an explicit list of things this read could not prove:
  `"graph_error"` (the graph snapshot raised — eligibility then
  reports an empty selection and every `parked_reason` as unknown, but
  the whole read still succeeds), `"channel_registration"` (the
  seat's channel is not currently `active` — never registered or
  closed), and `"stale_continuation"` (per entry in
  `intent["stale_continuations"]`, the durable "this seat will not
  auto-resume" journal `intent_revision.stale_continuations()` already
  maintains). An empty list is itself the fact that nothing was
  unreadable — it is always present, never omitted.
- `omissions` — which sections were dropped to fit `budget_tokens`
  (see below). Always present (possibly empty).

## Budget rule and omission order

Tokens are estimated exactly as specified: `len(json.dumps(body)) //
4`. Every fit check serializes the **prospective FINAL shape** — the
exact `Orientation.as_dict()` the caller receives, including `delta`
and the `omissions` list accumulated so far — and is re-checked after
each drop. A body that only fits before its own omissions disclosure is
added is therefore never mistaken for a fit, and each recorded omission
that pushes the final shape back over the threshold simply continues
the loop while a droppable section remains. When the final shape
exceeds `budget_tokens`, whole sections are dropped in this FIXED
order, stopping as soon as that final shape fits:

1. `evidence` — dropped entirely (it was only ever present because it
   was explicitly requested).
2. `eligibility` detail — the per-assignment `parked_reason` list is
   dropped; `eligibility["selected_node_ids"]` stays.
3. `work` detail beyond ids — `work["assignments"]` (state, branch,
   lease state, candidate sha) and `work["pending_operations"]` are
   dropped; `work` becomes `{"assignment_issue_ids": [...],
   "pending_corrections": {...}}`.

`directive`, `revision`/`cursor`, `pause`/hold state (carried inside
`directive`), every pending correction id, and `unknowns` are NEVER
dropped or truncated at any budget — if the body still exceeds
`budget_tokens` after all three drops, it is returned as-is rather
than truncating anything further. That irreducible-body exception is
the ONLY way an over-budget result is returned: while any documented
drop remains that could make it fit, the drop is taken.

## Cursor and delta semantics

`cursor` is `MAX(events.sequence)` read inside the call's own read
snapshot — the one durable, monotonic change marker. When
`since_cursor` is supplied, `delta.events` lists every event with
`since_cursor < sequence <= cursor` that the relevance resolver says
can change any section of THIS seat's orientation — `event_type`,
`aggregate_type`, `aggregate_id`, `sequence` and `occurred_at` only,
NEVER a payload body. `delta.changed` is `True` exactly when that list
is non-empty.

### The relevance resolver

`orientation._relevant_to_seat(connection, record, scope)` replaces the
old "is `aggregate_id` literally one of my ids" heuristic, which
silently dropped authoritative writes keyed by other ids —
`correction_id` (pending corrections), `operation_id` (pending
operations), `assignment_id` (assignments, eligibility), work
node/edge ids (eligibility), `lease_id` (`submitted_candidate_sha`) —
and lost them permanently the moment the caller advanced its cursor.
Resolution order, cheapest first:

1. the event's `aggregate_id` IS one of this seat's own durable ids
   (its project, cell, session/canonical session, or an assigned issue);
2. the durable scope fields the writer recorded in the event payload
   (`project_key`, `cell_id`, `session_id`, `issue_id`);
3. the durable row the aggregate id names — `correction_id` →
   `lead_corrections`, `operation_id` → `control_operations`,
   `assignment_id` → `lead_assignments`, node/edge ids → `work_nodes` /
   `work_edges`, `lease_id` → `worktree_leases`, `packet_id` →
   `subagent_packets`, and issue/project/cell/session aggregates
   directly.

**Fail-closed rule:** an event whose scope cannot be resolved at all is
treated as RELEVANT, never silently dropped. Re-reading a body that did
not change costs one read; dropping an event that did change loses it
forever.

Where a write's own event carried no resolvable scope after a removal,
the minimal scope was added to THAT writer's existing atomic event —
same transaction, no new event, no new table:
`lead_outbox.lead_correction.acknowledged` (`project_key`, `issue_id`),
`project_work_graph.work_graph.edge_removed` (`project_key`, read
before the `DELETE`), and
`worktrees.worktree.submitted_candidate_advanced` (`project_key`,
`issue_id`). `control_operations`, `lead_assignments` and the work-graph
node/upsert events already carried, or still durably resolve, their own
scope.

### Health before collapse

Unknowns and health — graph error, channel registration state, stale
continuations, the continuation fence, and any pause — are derived
BEFORE the collapse decision. The minimal three-key header
(`{"revision", "cursor", "delta"}` only, with no
`directive`/`identity`/`work`/`eligibility`/`evidence`/`unknowns`/
`omissions` keys at all) is returned ONLY when there are no relevant
events AND the seat is proven healthy: `unknowns` empty, no graph
error, no pause, no project pause, no continuation fence. Anything
else returns the expanded body, so a graph read failure that began
after the caller's cursor, a never-registered or closed channel, or a
recorded stale continuation stays explicit instead of being collapsed
into the same answer a healthy unchanged seat gets.

The collapse is a deliberate exception to the "`directive` is never
dropped" budget rule above: an unchanged, healthy seat needs no model
turn over the rest of the body, so the rest of the body is not sent.
The moment a relevant event lands — or the seat stops being provably
healthy — the full body (subject only to the ordinary budget rule) is
returned again, with any such event listed in `delta.events`.

## What this deliberately is NOT

- **Not a lifecycle authority.** `orientation()` never writes,
  supersedes, acknowledges, or decides dispatch/admission/readiness.
  Every fact is read straight through an existing reader
  (`work_context`, `scheduler.graph_snapshot`, `EventStore`,
  `ControlOperations`) and is exactly as fresh, and exactly as
  authoritative, as that reader already is elsewhere.
- **Not a second readiness model.** `eligibility` reports the SAME
  `scheduler.graph_snapshot()` / `selected_issue_ids()` selection every
  other dispatch caller (`cli._dispatch_idle_lead`,
  `work_context`'s own `ready_backlog`/`graph_parked`) already uses —
  there is exactly one graph-eligibility authority in this codebase,
  and this module never computes a competing one.
- **Not a second lifecycle writer.** No new table is introduced; no
  existing table gains a new writer through this module.
- **Not a replacement for `work-context`.** `work-context` remains the
  full, uncompacted read. `orientation` is a compaction and
  change-notification layer on top of the same durable state — and now
  behind the very same caller-authentication boundary — sized for a
  model that just needs to know "did anything I care about change, and
  if so what."

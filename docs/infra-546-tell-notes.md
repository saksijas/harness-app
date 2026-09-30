# INFRA-546: `tell` and `seat-state`

Review-contract notes (`docs/review-contract.md`) for the two compound
commands added here: `tell` (write) and `seat-state` (read). `work add`
and `settle` are out of scope for this change.

## Searched before adding anything

- **Durable instruction delivery.** `cli._lead_instruct` (INFRA-421)
  already records one `coordinator.instruction` `control_operations` row
  per project lead, delivered as `HERMES_CONTROL_READY` and acknowledged
  through `intake-ack`. That enqueue is now one shared helper,
  `ControlOperations.enqueue_instruction` (plus `instruction_text` and
  `live_lane_cell`), called by `lead-instruct`, `tell` and `work add`'s
  lead notification: the text is stripped and bounded before hashing,
  the dedup key is `coordinator.instruction:{cell}:{sha256}[:key:{k}]`,
  and a replay re-reads the existing row. No new `CONTROL_KINDS` entry,
  no new table. The same text to the same seat from `tell` and
  `lead-instruct` is one packet.
- **`hermes-command` intents.** `hermes_tools.py`'s intent boundary
  (`operator.instruction`, `FetchInstructionCommand` /
  `InstructionDispositionCommand` / `PendingInstructionsCommand`) is a
  different direction of instruction (operator to Orchestrator itself).
  `lead-instruct`, `explain`, `board` and `status` -- the direct analogs
  of `tell` and `seat-state` -- have no `hermes-command` intent
  counterpart, so neither do these two commands (the task's own
  conditional: "if the neighboring intents are").
- **Seat busy/account computation.** Correction db8ffa36 packet 1:
  `explain.load_seats` is the ONE place a seat's account, busy, held
  claims and pending seat decisions are computed; `explain`, `board` and
  `seat-state` all read it. `busy` is `not lead_wakes.seat_is_idle(...)`
  (a Stop newer than the last turn start is idle; a seat that never
  stopped is not proven idle) -- an active `work_claims` row is assigned
  work, reported separately as `claims`, never as activity. The account
  is the seat's latest completed account switch
  (`account_switch._latest_bound_for_seat(...)["destination_alias"]`),
  falling back to `project_cells.profile_alias` (`explain.seat_account`;
  `explain` used to show the profile alias alone).
- **Active-child counting.** `lead_children` (migration 0043) is the
  exact-once child ledger that replaced an earlier aggregate
  start/completion counter specifically because the counter could not
  stay correct under duplicate or reordered hook delivery. `seat-state`
  reads it directly (`state = 'started'`) instead of re-deriving a count
  from `subagent_packets` (a different ledger -- one bounded unit of
  delegated implementation work, not "is a child running").
- **Context occupancy.** `context_evidence.worker_id` is keyed by
  session id (`claude.py:1110`); `last_percent` is context *occupancy*,
  so "context left" is `100 - last_percent`. **Gap:** only the headless
  stream path writes `context_evidence`; interactive Claude seats (every
  lead today) write no row, `context.compacted` events carry no
  percentage, and transcript token counts live outside durable state.
  So `seat-state` reports `context_left_percent: "unknown"` for an
  interactive seat. Filling it needs a durable context writer for
  interactive seats; that is a follow-up, not this change.
- **Refusal codes.** Searched `refusals.py` for an existing seat-identity
  code to reuse. `seat_ambiguous`, `ambiguous_seat`, `seat_unbound`,
  `seat_not_alive`, `seat_occupied` all exist but address a different
  mechanism (cmux pane/binding identity for hook-originated seat
  registration), not resolving a caller-supplied SEAT alias to a
  `project_cells` row. Minted two new, non-colliding codes instead of
  reusing those: `seat_alias_unknown`, `seat_alias_ambiguous`.

## `tell SEAT "MSG" [--project P] [--key K] [--wait-ack SECONDS] [--json]`

- **Entry point.** `cli._tell`, dispatched from `cli.main` /`_main`
  (`args.command == "tell"`). No daemon tick, no route -- a synchronous
  CLI handler exactly like `_lead_instruct`.
- **State change and side effects.** On success: one
  `ControlOperations.record(kind="coordinator.instruction", ...)` call
  on the resolved cell/session, inside `ControlOperations`' own
  transaction, which also appends the operation's `events` row on the
  same connection (`record` -> `record_in` -> `notify_committed`). Before
  that, `readdress_to_session` may update any still-`published` rows
  addressed to a stale predecessor session for the same cell (the same
  seat-following repair `_lead_instruct` performs). No pane, no channel
  send, no cmux call of any kind -- verified structurally by
  `test_tell_refuses_a_caller_asserted_role_free_of_pane_typing`, which
  asserts the string `cmux` does not appear anywhere in `_tell`'s source.
- **Identity and revision checks.** `_resolve_seat` (via
  `_candidate_seats`) resolves SEAT against live `project_cells` rows
  (`state = 'active' AND session_id IS NOT NULL`), scoped by `--project`
  when given, in this order: exact `session_id`; the `project:lane`
  compound; a bare lane role (`development`/`harness`); a profile alias
  (`max-c`) or a bare project key, matched together so a name that is
  both is ambiguous. Only lead seats resolve: the Reviewer/Merger seat
  has no `project_cells` row. This runs *before* any write. Zero
  matches refuses `seat_alias_unknown`; more than one refuses
  `seat_alias_ambiguous` (with the candidate `project:lane` list in the
  payload); either way `_tell` returns before touching
  `ControlOperations` at all, so the refusal is zero-write by
  construction, not by a rollback.
- **Retry and recovery.** The dedup key is
  `coordinator.instruction:{cell_id}:{sha256(message)}[:key:{--key}]` --
  the task's own (seat, message digest, optional `--key`) tuple, keyed
  on the cell (the seat), like `_lead_instruct`'s own key, so a
  replacement session inherits the same pending packet rather than
  stranding it. `ControlOperations.record` treats a live (`state =
  'published'`) row under the same dedup key as a no-op and returns
  `None`; `_tell` then re-reads that row and reports
  `status: "already_queued"` (or `"already_acknowledged"`) with the
  *same* `packet` id -- a replay writes nothing new. With `--key` the
  packet is recorded `permanent` (correction db8ffa36 packet 2): the
  dedup spans `published` AND `acknowledged`, so a retry after the ack
  replays `already_acknowledged` with the same packet id instead of
  delivering the message a second time. Without `--key` an acknowledged
  text may be sent again (the `lead-instruct` rule). The message is
  stripped before hashing, so trailing whitespace does not fork a
  packet. `--wait-ack SECONDS` (`_poll_tell_ack`) is a
  bounded, read-only poll of `control_operations.state` -- it never
  re-sends, never touches the channel, and returns `"pending"` once its
  deadline passes rather than blocking forever.
- **Refusal behavior.** `seat_alias_unknown` / `seat_alias_ambiguous`
  (identity, above, zero writes); `empty_text` / `text_too_long` (same
  8000-character bound, `control_operations.INSTRUCTION_TEXT_LIMIT`,
  same "stored verbatim or refused whole, never truncated" rule) --
  refused before any `ControlOperations` call, zero writes. All three
  are plain `{"error": ...}` payloads (matching `_lead_instruct`'s own
  `empty_text`/`text_too_long`), annotated with `{code, meaning, clear}`
  by `refusals.annotate` under `--json` since `"error"` is one of
  `_PAYLOAD_CODE_KEYS`.

## `seat-state SEAT [--project P] [--json]`

- **Entry point.** `cli._seat_state`, dispatched the same way. Pure
  read: opens the database, resolves SEAT, runs four `SELECT`s, prints,
  closes. No transaction is ever opened.
- **State change and side effects.** None. `test_seat_state_writes_
  nothing` snapshots row counts across `project_cells`, `work_claims`,
  `lead_children`, `context_evidence`, `control_operations` and `events`
  before and after a call and asserts they are identical.
- **Identity checks.** The same `_resolve_seat` as `tell`; an unknown or
  ambiguous SEAT refuses the same two typed codes with zero reads of any
  other table (the refusal happens before the busy/waiting/children/
  context queries run).
- **Fields and their durable source (no field is ever scraped from a
  pane):**
  - `status` -- `"busy"` when the shared seat fact
    (`explain.load_seats`) says the turn journal has no Stop newer than
    the last turn start (`lead_wakes.seat_is_idle`); else `"waiting"`
    when `control_operations` has a `published` row for the session (or
    a seat-following row of the cell still addressed to a predecessor
    session) whose `kind` is in `control_operations.
    LEAD_ACTIONABLE_CONTROL_KINDS` (an outstanding directive the seat
    has not consumed -- `children.refill` and other silent-maintenance
    kinds are excluded, so a purely internal receipt never reports
    "waiting"); else `"idle"`. A seat holding a `published`, not yet
    acknowledged assignment offer reports `"busy"`, following
    `lead_wakes.seat_is_idle`'s own rule (Sol 3c73856e): a published
    assignment is work already handed to the seat and not yet consumed,
    so it fails the idleness check closed rather than reading as
    "waiting".
  - `active_children` -- `COUNT(*) FROM lead_children WHERE session_id =
    ? AND state = 'started'`.
  - `context_left_percent` -- `100 - context_evidence.last_percent` for
    the seat's session, rounded to one decimal; `"unknown"` when there
    is no row, which is always the case for an interactive seat (see the
    gap above).
  - `claims` -- active `work_claims` rows of the cell (assigned work).
  - `account` -- the latest `account_switch.bound` destination for the
    seat's profile alias, else `project_cells.profile_alias`, else
    `"unknown"` (the same `explain.seat_account` explain renders).
  - `decisions` -- the seat's open, gating seat-scoped operator
    decisions (a logged-out seat, a refused switch destination), each
    with its answer command, exactly as `board` shows them.
- **Retry and recovery.** Not applicable -- idempotent read, no retry
  semantics needed.
- **Refusal behavior.** `seat_alias_unknown` / `seat_alias_ambiguous`,
  identical to `tell`'s.

## Scope left out, deliberately

- Reviewer/Merger seats are out of scope: `project_cells.lane_role` is
  constrained to `{'development', 'harness'}` (migration 0054's CHECK;
  migration 0129 widened other tables but explicitly left this one
  alone), and `coordinator.instruction`'s addressing is itself
  cell-based. `tell`/`seat-state` inherit that same scope rather than
  inventing a parallel addressing model for seats this mechanism cannot
  reach yet.
- `--key` widens the dedup key; it does not replace the message digest
  in it. Two different messages sent with the same `--key` are still
  two distinct packets (their digests differ), so a retry whose text
  changed -- even by a timestamp -- is a NEW packet, never a no-op. What
  `--key` adds is permanence: the same key and the same (stripped) text
  is one packet forever, including after the ack, so a retry never
  delivers it twice; and the same text under a new key is a deliberate
  repeat. It never lets a caller overwrite an instruction with a
  different body under one key.

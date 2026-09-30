# INFRA-280 — Shared transport-state vocabulary

Vertical 4 of `docs/infra-280-inventory.md` §8 "Delivery state" and
§Consolidation order. Scope: one shared vocabulary/module for the three
delivery-state ledgers, **not** a table merge — each stays a genuinely
separate transport (see "Keep distinct" below). No schema change, no
behaviour change: every existing test in the modules touched here stays
green unchanged except for import/literal moves.

## The shared vocabulary

`src/hermes_orchestrator/transport_state.py` is the single place the
literal state strings and the predicates built on them now live, for all
three ledgers:

| Ledger | Enum | Values | CHECK-enforced? |
|---|---|---|---|
| `lead_assignments.state` | `LeadAssignmentState` | `published`, `acknowledged`, `superseded` | **Yes** — `migrations/0039_lead_assignments.sql:22-24` |
| `lead_terminal_wakes.state` | `LeadTerminalWakeState` | `pending`, `signaled`, `delivered`, `superseded` | No |
| `wake_deliveries.state` | `WakeDeliveryState` | `pending`, `claimed`, `delivered`, `admitted`, `completed`, `deferred`, `rejected`, `stalled`, `review_held` | No |

Lifecycles:

- **`lead_assignments`**: `published` → `acknowledged` → `superseded`, or
  `published` → `superseded` directly (a fresh dispatch epoch, a
  takeover rebind, or terminal ownership retiring an unconsumed packet).
- **`lead_terminal_wakes`**: `pending` → `signaled` (a `require_ack`
  transport reached a proven consumer, not yet acked) → `delivered`
  (the sole terminal acceptance signal, reachable from either `pending`
  or `signaled`); or `pending` → `superseded` directly.
- **`wake_deliveries`**: `pending` → `claimed` (bounded lease; an
  expired claim is reaped back to `pending`, never treated as free
  until it is) → `delivered` → `admitted` (INFRA-301's durable admission
  proof) → `completed`. A `delivered`/`admitted` wake can also become
  `rejected` (an explicit withdrawal), `stalled` (a completed-turn
  stall reconciliation gave up), or `review_held` (an explicit reviewer
  hold, released back to its prior state by `review_holds.resume`).
  `completed`/`stalled` rows can be revived to `pending` under a fresh
  event for the same candidate.

### Correcting the inventory's shorthand

The inventory's one-line gloss —
`` pending→claimed→delivered→admitted→completed / deferred / rejected /
system_held / project_paused / graph_blocked `` — does not equal the
literal set actually written to `wake_deliveries.state`, verified by
grepping every writer (`codex_merger.py`, `merger_turns.py`,
`candidate_withdrawal.py`, `cli.py`, `completed_turn_stall.py`,
`legacy_wake_requeue.py`, `review_holds.py`):

- **`system_held` / `project_paused` / `graph_blocked` are never written
  to the column.** They are `CodexMerger.register_wake`'s in-memory
  `WakeRegistration.state` return values, reported when a wake's durable
  row is left exactly as registered (still `pending`) without a claim —
  they describe *why* no claim was issued, not a value the column itself
  takes. `wake_delivery_holds_reviewer`/`WakeDeliveryState` never include
  them. INFRA-380 correction 9f9842ef adds two more of the same kind,
  named by `transport_state.WAKE_REGISTRATION_RECOVERY_CLAIM_LIVE`
  (`recovery_claim_live`: the live channel's exact thread/generation
  carries an unexpired owner-snapshot recovery claim, so admission
  retries later with zero writes) and
  `transport_state.WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS`
  (`predecessor_ambiguous`: the project's next pending wake durably
  carries `admission_identity_ambiguous`, a possibly live input, so no
  later wake may claim past it until that wake's own durable admission
  outcome changes). INFRA-380 correction 04a86433: "that wake's own
  durable admission outcome changes" is an event-derived LATCH
  (`transport_state.admission_identity_ambiguity_latched`), not "the
  single most recently journaled `wake_admission.*` row" — once an
  `admission_identity_ambiguous` `retry_pending` marker is journaled for
  a wake, it stays latched through any number of intervening transient
  `retry_pending` observations (`owner_unreadable`, `admission_
  uncertain`, ...) and clears only on a transition durably COUPLED to
  the authoritative admission row compare-and-set, enumerated in
  `transport_state.WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS`. INFRA-380
  correction 61c21e31: that set is `{wake_admission.committed}` alone —
  `.reconciled`/`.admitted` are preliminary proof observations
  `codex_queue._deliver_owner_only` journals through its own
  independent, already-committed write BEFORE ever attempting the
  authoritative `record_wake_delivery_success` CAS, so a reconciled or
  freshly-admitted proof can be durably observed and then LOST to a CAS
  miss (the claim lapsing, the channel moving, a competing writer); and
  `.pending_reconciled` is `PendingWakeAdmissions.reconcile`'s optional
  audit trim, appended in its own later transaction only after
  `record_pending_wake_admission`'s transaction (which already appended
  `.committed`) has returned, so it is never itself durably coupled to
  the row transition. Only `.committed` is appended in the SAME
  transaction as the row's `-> 'delivered'` CAS, strictly after that
  CAS's `rowcount == 1` check, so its durability and the row's admission
  transition are the same fact.
- **`stalled` and `review_held` are real column values** the inventory's
  shorthand omits (`completed_turn_stall.py`/`merger_turns.py`;
  `review_holds.py`). Included in `WakeDeliveryState`.
- **`deferred` is real** (guarded reads in `codex_merger.py:3609`
  reopen a `deferred` row on a fresh event) but this vertical never
  found a live writer for it inside the modules owned here —
  `merger_turns.py` (owned by the concurrent queue/graph vertical in
  this same worktree) is the most likely writer and was left unread in
  detail to respect that ownership boundary; `WakeDeliveryState` keeps
  the value since the guarded read proves it is reachable.

### Predicates that were re-derived independently, now shared

| Predicate | Constant / function | Previously restated at |
|---|---|---|
| A `wake_deliveries` row currently occupies the reviewer | `WAKE_DELIVERY_HOLDS_REVIEWER_UNCONDITIONALLY` (`delivered`, `admitted`) + `WAKE_DELIVERY_HOLDS_REVIEWER_IF_UNEXPIRED` (`claimed`, gated on `claim_expires_at`); pure-Python mirror `wake_delivery_holds_reviewer()` | `codex_merger._reviewer_is_held`'s inline `state IN ('delivered','admitted') OR (state='claimed' AND ...)` |
| A `wake_deliveries` row holds ANY custody (including an expired/undated claim) | `WAKE_DELIVERY_CUSTODY_STATES` (`claimed`, `delivered`, `admitted`) | `codex_merger._other_custody_exists`'s inline `state IN ('claimed','delivered','admitted')` |
| A `lead_assignments` row is still offerable/publishable | `LEAD_ASSIGNMENT_OFFERABLE_STATE` (`published`) / `lead_assignment_is_offerable()` | `lead_intake.LeadIntakePoll.next_offer`/`tick`, `channel_hub.ChannelHub.publish_pending` (repair pass + select), `channel_hub._acknowledge_in_transaction`, `lead_wakes.seat_is_idle` |
| A `lead_assignments` row is "live" (not yet retired) | `LEAD_ASSIGNMENT_LIVE_STATES` (`published`, `acknowledged`) | `lead_assignments.retire_terminal_in`, `lead_assignments.link_residual_in` |
| A `lead_terminal_wakes` row is still offerable/publishable | `LEAD_TERMINAL_WAKE_OFFERABLE_STATE` (`pending`) / `lead_terminal_wake_is_offerable()` | `lead_intake.LeadIntakePoll.next_offer`/`tick`/`reconcile_split_deliveries`, `lead_intake._settle_wake_and_channel`, `channel_hub.ChannelHub.publish_pending` (repair pass + select), `channel_hub._acknowledge_in_transaction` |
| A `lead_terminal_wakes` row is still outstanding (not yet accepted by its consumer) | `LEAD_TERMINAL_WAKE_UNDELIVERED_STATES` (`pending`, `signaled`) / `lead_terminal_wake_is_undelivered()` | `lead_wakes.LeadTerminalWakes.replay_undelivered`, `.mark_delivered` |

Every one of these call sites now imports the constant/predicate from
`transport_state` instead of restating its own literal(s); `codex_merger.py`
binds the shared frozensets into the SQL as parameter placeholders
(`state IN (?, ?)`) rather than string-formatting them, so the query text
and behaviour are unchanged.

## CHECK-constraint compatibility

`lead_assignments.state` is the only one of the three columns with a SQL
`CHECK` (`migrations/0039_lead_assignments.sql:22-24`,
`state IN ('published', 'acknowledged', 'superseded')`).
`tests/test_transport_state.py::test_lead_assignment_vocabulary_matches_the_live_check_constraint`
opens a fresh `Database`, reads `sqlite_master.sql` for the live
`CREATE TABLE lead_assignments` text, parses the CHECK's value list by
regex, and asserts it equals `LEAD_ASSIGNMENT_STATES` exactly — a future
migration that edits the CHECK without updating the enum fails this test
immediately.

`wake_deliveries.state` and `lead_terminal_wakes.state` were declared as
plain `TEXT NOT NULL` in their origin migrations (0004, 0023) and **no
migration in this tree (0001–0108) ever adds a CHECK to either** — verified
by grepping every migration file for `CREATE TABLE`/`RENAME` touching
either table. Adding one now would be a schema change, out of scope for
a vocabulary-only consolidation.
`tests/test_transport_state.py::test_wake_deliveries_and_lead_terminal_wakes_carry_no_check_constraint`
asserts this directly (no CHECK found in the live schema) and
demonstrates it concretely — a row with a state outside either enum's
vocabulary inserts into `wake_deliveries` without error. For these two
tables the vocabulary is enforced only by `transport_state` and by every
writer routing through its constants, never by SQLite.

## Tests

`tests/test_transport_state.py` (new):

- **Vocabulary vs. schema** — the CHECK-equality test above, plus the
  documented-absence test for the other two tables.
- **`wake_delivery_holds_reviewer` vs. `codex_merger._reviewer_is_held`** —
  parametrized over every `WakeDeliveryState` value crossed with
  none/expired/live `claim_expires_at`, inserting one real
  `wake_deliveries` row per case and asserting the real SQL-backed
  function and the pure-Python predicate agree; plus a dedicated case
  proving a wake never counts as holding itself.
- **`WAKE_DELIVERY_CUSTODY_STATES` vs. `codex_merger._other_custody_exists`** —
  same pattern, over every state.
- **`lead_terminal_wake_is_offerable`/`lead_assignment_is_offerable` vs.
  `lead_intake.LeadIntakePoll.next_offer`** — parametrized over every
  state of each table, seeding one active cell/channel registration and
  one row, asserting the poll offers the packet iff the shared predicate
  says so.
- **The same two predicates vs. `channel_hub.ChannelHub.publish_pending`** —
  same pattern, with `ChannelHub.publish` stubbed (via `monkeypatch`) to
  record which packets the real repair-then-select query handed it,
  since only that per-packet socket delivery is orthogonal to which rows
  are selected.

All parametrized cases pass — every state each table can actually hold
agrees with the shared predicate driven by the real decision code.

Every pre-existing test in `tests/test_lead_assignments.py`,
`tests/test_lead_wakes.py`, `tests/test_lead_intake.py`,
`tests/test_channel_hub.py`, `tests/test_codex_merger.py`, and
`tests/test_merger_turns.py` (deselecting the one pre-existing failure
named in this issue's Verification step, unrelated to this change)
passes unchanged.

## Deleted duplicate literal sets (file:line, before this change)

- `codex_merger.py` (`_reviewer_is_held`): inline SQL literal
  `state IN ('delivered', 'admitted') OR (state = 'claimed' AND
  claim_expires_at IS NOT NULL AND claim_expires_at > ?)` — was
  `codex_merger.py:325-327` (pre-change line numbers, commit
  `73eb79a1`; see current `_reviewer_is_held` for the parameterized
  replacement).
- `codex_merger.py` (`_other_custody_exists`): inline SQL literal
  `state IN ('claimed', 'delivered', 'admitted')` — was
  `codex_merger.py:1296` (pre-change line number, commit `73eb79a1`).
- `lead_assignments.py`: every occurrence of the bare literals
  `'published'`/`'acknowledged'`/`'superseded'` across `publish_in`,
  `rebind_cell_in`, `acknowledge_in`, `supersede_published_in`,
  `supersede_acknowledged_in`, `retire_terminal_in`, `link_residual_in`,
  `live_for_issue_session_in`, and `pending_for_session` — roughly 20
  sites (the module's own event-payload strings recording a prior
  state for audit, e.g. `"predecessor_state": "acknowledged"`, are left
  as plain literals: they are historical record, not decision logic).
- `lead_wakes.py`: the literal state transitions in
  `_commit_reporting_insert`'s and `commit_coordinator_action_in`'s
  `INSERT`s, `pending`/`signaled`'s `_in_states` calls,
  `replay_undelivered`, `mark_signaled`, `mark_resignaled`,
  `awaiting_ack`, `mark_delivered`, and the two `lead_assignments`
  literals (`'published'`, `'acknowledged'`) inside `seat_is_idle`.
- `lead_intake.py`: the `lead_terminal_wakes`/`lead_assignments`
  offerable-state literals in `next_offer` (both candidate selects),
  `tick`'s repair pass, `reconcile_split_deliveries`, `acknowledge`
  (the non-composed-target branch), `_settle_wake_and_channel`, and
  `tick`'s assignment select. (`lead_intake_deliveries`,
  `lead_corrections`, `control_operations`, and `channel_events`
  literals in the same file are untouched — different tables, outside
  this vertical's three-ledger scope.)
- `channel_hub.py`: the `lead_terminal_wakes`/`lead_assignments`
  literals in `publish_pending`'s repair pass (two `UPDATE ... SET
  state = 'superseded' ... WHERE state != '...'` statements) and its
  two candidate selects, plus `_acknowledge_in_transaction`'s
  assignment-acknowledge and wake-deliver CAS statements. (The
  `channel_events`/`control_operations`/`lead_corrections` literals in
  the same file are untouched.)

## Kept distinct (unchanged, per inventory §Keep distinct)

- The three tables themselves — `wake_deliveries` (external Codex/GitHub
  candidate delivery), `lead_assignments` (internal packet publish/ack),
  `lead_terminal_wakes` (internal terminal-wake outbox) — remain separate
  tables with separate idempotency keys. This vertical unifies only the
  *vocabulary* naming their states, never their storage.
- `subagent_packets.state` (an attempt/execution lifecycle, not a
  delivery envelope — inventory §8's own caveat) and
  `lead_intake_deliveries.state` (a fourth, distinct transport-admission
  ledger with its own CHECK, `migrations/0029_lead_intake_delivery_states.sql`)
  are untouched — out of this vertical's three-ledger scope.
- Review judgment (`reviews`/`submitted_verdicts`) vs. CI/verification
  evidence (`verification_receipts`/`candidate_provenance`) vs. external
  delivery (GitHub PR state, `wake_deliveries` dispatch/admission
  columns) vs. artifact lifetime (`work_nodes`/`work_node_bindings`) —
  all unchanged; none of this vertical's edits touch those tables or
  their decision code.

## Remaining compatibility readers / not done in this vertical

- `merger_turns.py`, `candidate_withdrawal.py`, `cli.py`,
  `completed_turn_stall.py`, `legacy_wake_requeue.py`, `review_holds.py`,
  and `reviews.py` all still write/read `wake_deliveries.state` with
  their own inline literals — none of these files are owned by this
  vertical (the issue scopes `codex_merger.py` to "wake_deliveries state
  literals only," and none of the other files are in this vertical's
  file list at all), so they were read only far enough to build an
  accurate vocabulary and were not edited. They remain literal,
  independent restatements of the same vocabulary and are the natural
  next-vertical candidates if this consolidation continues.
- `intent_revision.py` (writer of `lead_terminal_wakes` → `superseded`
  and reader of `lead_assignments`/`lead_terminal_wakes` state) and
  `decision_inbox.py` (reader of `lead_terminal_wakes`) are likewise
  outside this vertical's owned-file list and were left unedited.
- Within `codex_merger.py`, roughly 40 additional individual
  `wake_deliveries` CAS write statements (each a one-time state
  transition literal, e.g. `state = 'pending' ... AND state =
  'delivered'`) were intentionally left as-is: the issue names
  `_reviewer_is_held`'s re-derived state *list* (plus, by the same
  reasoning, `_other_custody_exists`'s) as the duplicated *predicate*
  to consolidate — a one-time transition literal inside a single CAS
  statement is not an independently re-derived predicate, and rewriting
  every one of them is a larger, separate vertical given the file's
  size (6500+ lines) and this issue's explicit "no behaviour change"
  bound.

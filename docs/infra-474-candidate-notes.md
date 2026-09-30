# INFRA-474 candidate notes

Delta step 3 toward INFRA-437. This slice unifies the **channel-push**
predicate — "has this packet been pushed (and acked) on the dedicated
channel" — which is what `ChannelHub.publish_pending` computes and what
`roles status` now reports as `pending_push`. It does **not** unify
every path a packet might reach a lead through: see "Scope, precisely"
and "What is left" below, corrected after a pre-submit critique on
commit `324bfccc` found the original framing ("one lead inbox... pending
for lead X") overclaimed against two other query sets in `lead_intake.py`
this slice never touches.

## Search for an existing shape (review-contract §5)

Before adding anything, searched for an existing "derived read model over
several delivery-state tables" pattern to extend rather than a new
mechanism:

* `channel_events` (`migrations/0033_channel_hub.sql` onward) is already
  a shared per-`(kind, packet_id, session_id)` delivery/ack ledger for
  four of five kinds, and `ChannelHub._acknowledge` already settles
  assignment, terminal-wake, control-operation and seat-packet ACKs
  through ONE transaction against it (`src/hermes_orchestrator/
  channel_hub.py:3514`). A correction is deliberately excluded from that
  ACK (its docstring explains why: a transport receipt is not the same
  fact as the lead having fetched and accepted the correction's content
  — that stays the two-step `fetch_correction`/`ack_correction` protocol
  `prompts/claude-lead.md` documents). **Conclusion: the ack path is
  already unified for everything except the correction's deliberately
  different semantic accept, and that difference is intentional, not
  duplication — this candidate does not touch `_acknowledge`.**
* `transport_state.py` is the precedent for exactly this kind of
  consolidation: it already did the analogous unification for
  *vocabulary* ("every reader restated its own literal strings for the
  same states"). This candidate does the analogous thing for
  `ChannelHub.publish_pending`'s *pending-push selection query*
  specifically — not, it turns out, for every pending-selection query in
  the codebase (see below).
* `decision_inbox.py` and `OperatorDecisions.inbox`
  (`dashboard_sources.py:1931`) are each a single-table inbox pattern,
  not cross-kind.
* What was actually consolidated, and is this candidate's whole job: the
  SELECT side of `ChannelHub.publish_pending`, which had five
  hand-duplicated blocks (correction, terminal wake, assignment, control
  operation, seat packet), each restating its own "is this still pending
  on the channel" predicate and its own `cell_id`/`session_id`
  resolution.

## Scope, precisely (corrected after pre-submit critique on 324bfccc)

`lead_inbox.pending_push_entries` (renamed from `pending_inbox_entries`;
`pending_push_counts_by_session`, renamed from
`pending_inbox_counts_by_session`) answers **"what has not yet been
pushed (or acked) on the channel"** — exactly
`ChannelHub.publish_pending`'s own prior predicate, now read through one
query instead of five duplicated ones. It does **not** answer "is
anything pending for lead X" in the fuller sense the issue's outcome
describes, because two more, separately-predicated per-kind query sets
in `lead_intake.py` are not folded into it in this slice:

* `LeadIntake.next_offer` (`lead_intake.py` ~655-765) — the Stop-hook
  poll fallback a session calls directly. Differs from the channel-push
  predicate in three ways: (a) it filters control operations on
  `SILENT_MAINTENANCE_CONTROL_KINDS` alone, not
  `NOT_CHANNEL_DELIVERED_CONTROL_KINDS`, so it DOES offer a
  seat-originated op (e.g. `lead_input.received`) that the channel-push
  predicate deliberately excludes (INFRA-507) — offered only at the Stop
  boundary, by design; (b) it has no `channel_events` check on terminal
  wakes at all (every `state = 'pending'` wake for the session is a
  candidate, full stop); (c) it counts a seat packet the moment it is
  `state = 'published'`, with no requirement that a `channel_events` row
  exist for it yet, unlike the channel-push predicate's seat-packet
  branch (see that branch's test,
  `test_seat_packet_without_a_channel_event_yet_is_not_offered_here`).
* `LeadIntakeRouter.tick` (`lead_intake.py` ~1362-1450) — the
  seat-announcement fallback. A THIRD separately-predicated query set,
  keyed against `lead_intake_deliveries` rather than `channel_events`,
  and it filters its own `NOT_CHANNEL_DELIVERED_CONTROL_KINDS`
  placeholders independently at `lead_intake.py` ~1425-1440 — **this
  candidate's original claim that INFRA-507's kind-set swap collapsed to
  "one call site instead of two" was wrong; it is still two**:
  `lead_inbox.py`'s control-operation branch, and this one in
  `lead_intake.py`, which this candidate does not touch or reduce.

Folding those two into one query alongside the channel-push predicate is
real follow-up work (see "What is left"), not attempted here. Renaming
away from "inbox" (which implied full coverage) to `pending_push`
(which names exactly what is computed) is the direct fix for the
overclaim; the `lead_inbox.py` module docstring carries the same
explanation in full, next to the query itself.

## What changed

**New module `src/hermes_orchestrator/lead_inbox.py`.** No new table, no
migration (a plain derived query needs neither, and this avoids the
activation-gate migration-numbering question entirely).
`pending_push_entries` is ONE SQL statement: a `UNION ALL` of five
branches, each branch a **verbatim copy** of the predicate
`publish_pending` used to run separately — same state checks, same
`NOT EXISTS`-against-`channel_events` acked/superseded exclusions, same
`assignment_replay_holds` exclusion, same never-channel-delivered-kind
filter, same correction-to-active-development-cell resolution. Each
branch selects an explicit `rank` (its position in the sequence
`publish_pending` walked: correction=0, wake=1, assignment=2,
control=3, seat packet=4) and its own table's `rowid AS src_rowid`, and
the query carries one explicit outer `ORDER BY rank, created_at,
src_rowid` — **not**, as the first version of this candidate had it, an
implicit reliance on SQLite concatenating `UNION ALL` arms in the order
written with no outer `ORDER BY` (pre-submit critique on `324bfccc`:
that behavior is not guaranteed by the SQL standard, only observed in
practice). The explicit rank makes the ordering guarantee independent of
engine behavior and still byte-identical to `publish_pending`'s prior
per-kind-grouped sequence. `pending_push_counts_by_session` folds the
entries into `{session_id: {kind: count}}`.

**`channel_hub.publish_pending`** now loops once over
`pending_push_entries(self._database)` instead of five separate
`SELECT` + `for` blocks. A new kind means one new branch in
`lead_inbox.py`; this loop never changes again. The "repair" pass just
above it (superseding stale `channel_events` rows for packets that left
their source table's offerable state through another path) is untouched
— that is delivery hygiene, not selection, and INFRA-507 (see below)
also extends it.

**`cli._roles_status`** now reads `pending_push_counts_by_session` once
per invocation (one query, reused across every role row) and prints
`pending_push: total=<n> <kind>=<count> ...` under each role whose
observed session has anything pending a channel push, and carries the
same `pending_push`/`pending_push_total` fields in `--json`.

**Untouched, deliberately:** `ChannelHub.publish` (the actual push +
`INSERT OR IGNORE` into `channel_events`), `ChannelHub._acknowledge` (the
shared ACK transaction), the correction's own fetch/ack protocol,
`LeadIntake.next_offer`, `LeadIntakeRouter.tick`, and
`lead_assignments`/`lead_corrections`/`lead_terminal_wakes`/
`control_operations`/`seat_packets` themselves (their own rows still
hold content; only the channel-push *read* moved to one place). No new
mutating entry point exists in this candidate, so the review-contract's
per-operation state-change/identity/replay/refusal checklist has nothing
new to apply to — the only actual mutation on this surface
(`ChannelHub.publish`, called once per row exactly as before) is
unchanged and stays covered by the existing `tests/test_channel_hub.py`
suite.

## Reconciling with INFRA-507

INFRA-507 (`feature/infra-507`) was "submitted, not yet merged" when this
candidate started (per the brief) and merged into `origin/main` as PR
#425 (commit `41cc7498`, squash) *while this candidate was in progress*.
This worktree re-fetched and rebased onto the post-merge `main`
(`git fetch origin && git rebase origin/main`, base now `773db862`,
INFRA-471) rather than reconciling against a still-unmerged branch,
per "Verify handoff vs durable state" / "Stacked-branch squash refresh":
the merged commit is the durable fact, not the branch tip.

The rebase produced exactly one conflict, in
`src/hermes_orchestrator/channel_hub.py`, at precisely the two spots the
task brief predicted:

1. The `control_operations` import block: main now imports
   `SEAT_ORIGINATED_CONTROL_KINDS` and `NOT_CHANNEL_DELIVERED_CONTROL_KINDS`
   (INFRA-507) where this candidate's base only had
   `SILENT_MAINTENANCE_CONTROL_KINDS`. Resolved by keeping
   `SEAT_ORIGINATED_CONTROL_KINDS` (still needed in `channel_hub.py` --
   INFRA-507's second commit uses it directly inside `_replay`, which
   this candidate does not touch) and dropping
   `NOT_CHANNEL_DELIVERED_CONTROL_KINDS` from `channel_hub.py` (moved to
   `lead_inbox.py` instead, below).
2. The five `publish_pending` selection blocks: main's side carried
   INFRA-507's edit to the control-operation block (swapping
   `SILENT_MAINTENANCE_CONTROL_KINDS` for
   `NOT_CHANNEL_DELIVERED_CONTROL_KINDS`); this candidate's side had
   already deleted all five blocks in favor of the one
   `pending_push_entries` loop. Resolved by keeping this candidate's
   unified loop (dropping the now-superseded per-kind blocks entirely)
   and folding INFRA-507's kind-set change into `lead_inbox.py`'s
   control-operation branch instead: it now imports and filters on
   `NOT_CHANNEL_DELIVERED_CONTROL_KINDS` (silent maintenance ∪
   seat-originated), not `SILENT_MAINTENANCE_CONTROL_KINDS` — matching
   live `main` exactly. **Correction to an earlier version of these
   notes:** this is not "one call site instead of two" — `lead_intake.py`
   ~1425-1440 (`LeadIntakeRouter.tick`) still filters
   `NOT_CHANNEL_DELIVERED_CONTROL_KINDS` itself, independently, and this
   candidate does not touch or reduce that. It remains two call sites
   for that kind-set filter (`lead_inbox.py`'s control-operation branch,
   and `lead_intake.py`'s `tick`), exactly as many as before this
   candidate — this candidate only removed the *third* duplicate that
   used to also live inline in `channel_hub.py`.

The repair-transaction addition INFRA-507 made (superseding a stale
`channel_events` row for a seat-originated op) lives entirely inside the
"repair" section above `publish_pending`'s selection loop, which this
candidate never touched — it merged with no conflict and needed no
change. `lead_intake.py` (INFRA-507's separate seat-announcement query)
and `ChannelHub._replay` (INFRA-507's second commit) are both outside
this candidate's diff and merged clean.

Verified post-rebase: `ruff check` clean, `python -c "import
hermes_orchestrator.channel_hub, hermes_orchestrator.lead_inbox,
hermes_orchestrator.cli"` clean, and the full `tests/test_channel_hub.py`
suite (206 cases, INFRA-507's count) passes unchanged through the
rebased unified loop.

## Migration / activation

None. No schema change: `lead_inbox.py` is a query over existing tables,
not a new table or a persisted `VIEW`. The activation-gate
migration-numbering constraint (checkout migration max vs. live schema
version) does not apply to this candidate.

## Scope: smallest coherent slice, and what is left

Implemented (the channel-push predicate, in full):

* One query, `lead_inbox.pending_push_entries`, answers "what has not
  yet been pushed on the channel" across every kind (correction,
  terminal wake, assignment, control operation, seat packet), with an
  explicit `rank`/`created_at`/`src_rowid` `ORDER BY` rather than
  implicit arm-concatenation order.
* `publish_pending` drives its one push loop from that one query — the
  five duplicated selection blocks that used to live inline in
  `channel_hub.py` are gone.
* `roles status` shows each role's pending-push count, in both text and
  `--json`, named `pending_push` to match exactly what it computes.
* Adding a new wake kind to the channel-push path now means one new
  branch in `lead_inbox.py`; `publish_pending`'s loop is generic over
  kind already.

Left for a follow-up (not attempted here, to keep this slice reviewable
and zero-risk to the live delivery/ack invariants, which carry a long
list of prior corrections — INFRA-198, INFRA-238, INFRA-245, INFRA-297,
INFRA-302, INFRA-393 — none of which this candidate's diff touches):

* **Folding `LeadIntake.next_offer` and `LeadIntakeRouter.tick`'s two
  separate Stop-hook query sets into `lead_inbox.py`** — this is the gap
  the pre-submit critique surfaced. Both are real, independently-tested
  fallback paths with their own deliberate predicate differences from
  the channel-push set (seat-originated kinds, wake exclusion, seat-
  packet readiness — see "Scope, precisely" above); unifying them means
  either parameterizing `lead_inbox.py`'s branches per caller or adding
  new branches, and re-proving `LeadIntake`/`LeadIntakeRouter`'s own
  test suites against the change. A genuine "is anything pending for
  lead X, full stop" answer needs this step done first.
* Materializing the pending-push set as an actual persisted
  table/`VIEW` rather than a derived query, if a future consumer needs
  to join against it in SQL rather than read it from Python.
* Folding the correction's own two-step accept into the same
  `channel_events` ACK ledger the other three kinds share — the notes
  above explain why that is a deliberate, documented design choice
  elsewhere (`_acknowledge`'s docstring), not an oversight this delta is
  asked to fix.
* Reviewer-seat coverage beyond what INFRA-419 (already Done) already
  routes through `channel_events`/`publish_pending` — `lead_inbox.py`'s
  seat-packet branch already includes it, since
  `seat_packets`/`HARNESS_PACKET_READY` was one of the five branches
  unified.

## Tests

* `tests/test_lead_inbox.py` (new): direct coverage of
  `pending_push_entries`/`pending_push_counts_by_session` against the
  real schema (distinct 32-hex ids per row, ISO `created_at` timestamps,
  via `Database.open` + real migrations) — one test per branch's
  pending/excluded cases (state, acked/superseded exclusion, replay
  hold, maintenance-kind filter, seat-packet's pending-channel-event
  requirement, correction's no-active-development-cell skip), a
  cross-kind ordering test (now proving the explicit `rank`/`src_rowid`
  `ORDER BY`, not arm-concatenation order), a `session_id`-filter test,
  and counts-by-session tests.
* `tests/test_channel_hub.py` (unchanged): the full existing
  `publish_pending`/delivery/ack suite, now exercised through the new
  unified loop — this is the acceptance criterion "existing assignment/
  correction/work-ready delivery tests pass unchanged against the
  inbox" run literally.
* `tests/test_cli.py`: one new test asserting `roles status --json` and
  text output surface `pending_push`/`pending_push_total` for a role
  with a pending assignment.

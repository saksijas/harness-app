# INFRA-563 candidate notes: bounded, self-settling Coordinator decisions

Base: `origin/main` at `c4d18457`. Three slices land in parallel; each owns
one section of this file.

## A. Dedupe at the source and auto-resolve with a receipt (parts 1+2)

### Evidence and root cause

The live db held 2,307 pending `response_watchdog_uncertain` decisions,
2,156 of them for session `0c257ebc` / issue `1ALL-3571`. A read-only
look (`sqlite3 -readonly`) shows why: every row had a distinct
`request_key`, `response_watchdog:channel_event:<event_id>`. The key
named the DELIVERY, not the condition. Each new `HERMES_ASSIGNMENT_READY`
delivery to the same unresponsive seat went through its own deadline,
found the same unrecognized pane, and raised its own decision. The
existing dedupe (`OperatorDecisions.raise_request_in` looking up a
pending row by `request_key`, backed by the partial unique index
`operator_decisions(request_key) WHERE status = 'pending'` from
migration 0061) never matched. All 2,426 watchdog rows ever raised map
to only 54 distinct (cell, session, issue, category) conditions.

Nothing resolved those rows when their condition cleared. The only
consumer, `ResponseWatchdog.rearm_after_decision`, refuses once the
packet is acknowledged (`packet_settled`) or the seat moved
(`seat_changed`), so an operator answer could not change anything. The
rows stayed pending indefinitely.

### Changed operations

#### A1. Raising a watchdog decision (`_record_uncertain`, `_record_login_expired`, `_record_destination_refused`, `_record_identity_unverified`)

- **Entry point.** `ResponseWatchdog.tick()`, called each daemon tick by
  `_run_daemon` through `cli._response_watchdog_tick`. There is no new
  entry point.
- **State change.** The only change is the `request_key`, which now
  comes from `response_watchdog.condition_request_key(condition, cell_id,
  session_id, issue_id, qualifiers)`:
  `response_watchdog:<condition>:<cell>:<session>:<issue>[:<qualifier>...]`
  for `uncertain`, and
  `response_watchdog:<condition>:<cell>:<session>[:<qualifier>...]` for
  the seat-scoped categories (`login_expired`, `destination_refused`,
  `identity_unverified`, listed in
  `operator_decisions.SEAT_SCOPED_WATCHDOG_DECISION_CATEGORIES`).
  Critique N1: a seat-scoped condition is about the seat, and its
  `issue_id` is only a guess from the seat's newest assignment. Keying on
  that guess would split one seat condition into several decisions.
  The qualifiers are the destination alias and refusal reason for
  `destination_refused`, and the destination alias for
  `identity_unverified`. The delivery's correlation id is no longer in
  the key. Everything else stays in one transaction as before: one
  `operator_decisions` row when none is pending under the key, plus the
  delivery's `response_watchdog.inspected` event recording the
  `decision_id` it is held on.
- **Identity checks.** These are unchanged: the packet is still
  outstanding, the delivery's event count matches (CAS), and the seat
  snapshot is re-read inside the transaction. Dedupe uses the existing
  shape: the pending row with the exact key, enforced by the 0061
  partial unique index.
- **Replay.** A later look at the same condition, whether from a new
  delivery, the next tick or a restarted watchdog, finds the pending row
  and returns it with `created=False`. It writes no decision row. The
  delivery's own event names that same `decision_id`. Every delivery
  held on the shared decision consumes it independently through
  `rearm_after_decision`, which already checks the decision's cell and
  session against the delivery's. Because the key includes both, they
  always match. Once the row leaves `pending` the key is free again, so
  a condition that recurs later raises one new decision.
- **Shared-decision facts (critique S4).** When a raise dedupes onto
  the existing row (`created=False`), the raiser refreshes that row's
  facts and options in the same transaction. There was no existing
  facts-update path in `operator_decisions.py`, so I added
  `refresh_pending_request_in(connection, decision_id=, facts=, options=)`.
  It is one `UPDATE ... WHERE decision_id = ? AND status = 'pending'`
  that refuses empty options. `ResponseWatchdog._refresh_shared_decision_in`
  counts the outstanding deliveries held on the decision. When there are
  two or more, it sets the facts `held_deliveries=<N>` and
  `held_packet_ids=<a,b,...>`, replacing any earlier values. It also
  suffixes every `Reject...` option label with
  `(applies to all N held deliveries)`, because every held delivery
  consumes the same answer.
- **Refusal.** The existing refusals in `raise_request_in` are
  unchanged.

#### A2. Auto-resolve sweep (`ResponseWatchdog.settle_moot_decisions`)

- **Entry point.** This is the first step of `ResponseWatchdog.tick()`,
  so it runs on the daemon's existing per-tick watchdog call. No new
  loop was added. It can also be called directly.
- **State change.** One `BEGIN IMMEDIATE` covers the whole sweep. For
  each pending decision whose category is in
  `RESPONSE_WATCHDOG_DECISION_CATEGORIES` and whose condition has
  cleared, it does two things:
  - It runs `OperatorDecisions.withdraw_request_in`. This is the existing
    `withdraw_request` harness self-answer, factored so it can run
    inside the caller's transaction. It is a CAS from `pending` to
    `rejected` that sets actor `harness` and stores the reason as the
    answer and source message.
  - It appends one `operator_decision.auto_resolved` event: aggregate
    `operator_decision`/`<decision_id>`, correlation id set to the
    request key, actor `harness`, and a payload with `reason`, `status`,
    `category`, `project_key`, `issue_id`, `cell_id` and `session_id`.
    This event is the receipt.

  A delivery that was held on the withdrawn decision is then released
  through the ordinary consume path later in the same tick. It becomes
  terminal `operator_declined` when the seat is unchanged (for example,
  the issue is terminal), or stays inert (`seat_changed`) when the
  session was replaced.
- **Identity checks.** All are read inside the sweep's transaction, and
  the first one that matches wins:
  1. `session_ended`: the `project_cells` row for the decision's cell is
     missing, names another session, has no session, or is not in a
     live state (`starting`, `active`, `handoff_required`, `paused`).
  2. A decision that an outstanding delivery is still held on is left
     pending. Only the session check above can settle it (critique M1).
  3. `issue_terminal`: the category is not seat-scoped (only
     `uncertain`), and the decision's `issue_id` has an
     `admitted_issues` row whose state is in
     `queue.TERMINAL_ISSUE_STATES`. Critique M1: a seat-scoped
     decision's issue is only a guess, so a done issue must never
     withdraw it and decline an unrelated held delivery.
  4. `message_acknowledged`: no semantically outstanding delivery (the
     tick's own `_OUTSTANDING_DELIVERIES_SQL`) has a latest watchdog
     outcome that is a decision outcome naming this `decision_id`. In
     other words, every message the decision held was acknowledged or
     its delivery was superseded.

  Only the watchdog's own four categories are ever read. Authority,
  coordinator-action and other categories are never touched, and
  `withdraw_request_in` refuses any category outside
  `HARNESS_WITHDRAWABLE_CATEGORIES`.
- **Replay and recovery.** A second sweep finds nothing pending that
  qualifies and writes nothing, as tested. A crash before commit leaves
  nothing behind, and the next tick reaches the same verdict from
  durable state.
- **Competing resolve.** The operator's `apply`/`resolve` and the sweep
  both CAS on `status = 'pending'`. Whichever commits first wins. If
  the operator wins, `withdraw_request_in` matches zero rows, returns
  `False`, and no receipt is written, as tested. If the sweep wins, the
  operator's later resolve refuses with the existing
  `DecisionRefused("no pending decision carries this id; nothing
  changed")`.
- **Refusal.** `withdraw_request_in` raises `DecisionRefused` with zero
  writes on a non-withdrawable category or a blank answer.
  `withdraw_request`, which `lead_binding_heal` uses, keeps its behavior
  and now delegates to it.

### Gating categories are included on purpose

`login_expired`, `destination_refused` and `identity_unverified` are
gating categories. The harness may withdraw one only after its condition
clears, which means the session ended or no outstanding delivery is held
on it. At that point the decision can only be moot:
`rearm_after_decision` refuses once the packet is settled or the seat
moved. If such a row stayed pending, it would hold the seat for no
reason. Every other authority category is still never self-answered.

After M1, `issue_terminal` can only apply to an unheld `uncertain`
decision, which `message_acknowledged` would also settle. It is kept as
the more specific receipt label.

### Existing backlog

The Coordinator already bulk-resolved the backlog. The live db now has
zero pending watchdog decisions: 2,422 `rejected` and 4 `approved`. The
sweep selects rows by category and `decision_id` rather than by key
shape. On its first pass, any legacy per-delivery row that is still
pending converges under the same three checks, usually
`message_acknowledged` or `session_ended`. No migration or backfill is
needed.

### Tests

`tests/test_response_watchdog_decision_dedupe.py` uses `Database.open`
and distinct session and issue ids, and runs through `tick()` and
`_run_daemon`:

- Repeated looks at four deliveries on one seat produce exactly one open
  decision, with the condition key. A replayed tick and a restarted
  watchdog write zero rows.
- The decision auto-resolves when the session is replaced
  (`session_ended` receipt), and a replay writes no second receipt.
- The four-delivery test also checks the S4 refresh:
  `held_deliveries=4`, four packet ids, and the reject label ends with
  `(applies to all 4 held deliveries)`.
- `test_a_terminal_issue_settles_only_an_unheld_decision`: while a
  delivery is held, a terminal issue leaves the `uncertain` decision
  pending. After the ack, it resolves with the `issue_terminal` receipt.
- `test_a_seat_scoped_decision_survives_the_guessed_issue_being_done`
  (M1): a `login_expired` decision whose guessed issue is done, raised
  for an unrelated delivery, stays pending. The delivery is not declined,
  and the key has no issue segment (N1).
- A different condition on the same session (`login_expired` and
  `uncertain`) and a different session are neither merged nor resolved.
  Acknowledging one message resolves only its decision
  (`message_acknowledged`), and replacing one session resolves only
  that session's decision.
- A competing operator resolve wins, so the sweep's CAS writes nothing
  and records no receipt. A non-watchdog category is refused.

## Part 4: renew a binding automatically when only its revision is stale

**Incident.** 1ALL-3025's candidate `b37203887aa1` was held for 8 hours on
`wake.graph_blocked: "scope changed; explicit binding renewal required"`.
The binding `roadmap:pr2:1all-3025` was at revision 1 (bound 2026-09-20).
A plan re-import on 09-22 re-upserted the node and dropped its declared
claims to `[]`, so its `scope_hash` stopped matching. The binding kept its
execution node (`issue:1ALL-3025`) and its completion policy
(`{"kind":"manual"}`). The Coordinator renewed it by hand with
`work-graph bind` (revision 1 to 2) and then approved the
`graph_blocked` coordinator action the hold had filed.

**Entry points.** The renewal runs where `graph_blocked` is evaluated:
- `CodexMerger.register_wake`: the claim, on its own `BEGIN IMMEDIATE`
  transaction.
- `CodexMerger.admit_wake`: the adopt step, on its own transaction.
- `MergerTurnService._release_one`: the release pass. It runs before
  the pending-decision hold, so a decision the hold already filed no
  longer blocks the release.
- `MergerTurnService.resume_graph_blocked_settlements`: runs before its
  advisory read.

The first two call `CodexMerger.review_readiness_renewing_in` on the
transaction they already hold. The last two call
`CodexMerger.renew_stale_review_bindings`. That method first does an
advisory read, then opens a transaction only when the wake is held on
`STALE_BINDING_REASON`. Critique N3: `review_readiness_renewing_in`
itself returns the unrenewed readiness while the durable system hold
(`system_winddown.system_hold`) is set. This covers `admit_wake` too, and
the release and settlement passes, which were already gated.
The helper renews only when `review_readiness` refuses with exactly
`STALE_BINDING_REASON`. After renewing, it reads readiness again, so the
wake proceeds on the same pass or the next one.

**State change.** `graph_lifecycle.renew_stale_binding_in` calls
`bind_node_in`, which is the `work-graph bind` code path. There is no
second renewal mechanism. It passes the binding's own `execution_node`,
its own stored completion policy, and its current `revision` as the CAS
token. `bind_node_in` bumps the revision, rewrites `scope_hash` and the
claims snapshot, and journals `work_graph.binding_changed`. In the same
transaction the renewal journals one `work_graph.binding_auto_renewed`
receipt. The receipt holds: node, project, issue, execution node,
completion sha256, from/to revision, from/to scope hash, and the trigger
(`source`, `event_id`). If readiness then permits the review, the
pending `graph_blocked` Merger coordinator action for **this wake's
event id only** is resolved through the existing
`coordinator_actions.resolve_cured_merger_actions_in` (approved,
`retry`, `coordinator_action.resolved`). That function gained an
optional `work_ref` filter so a cure proven for one wake never resolves
another wake's decision. Critique S1: it also gained `actor` (default
`operator`), which passes through to `OperatorDecisions.resolve_in`. The
renewal passes `actor="harness"`, so the decision row's `actor` and the
`coordinator_action.resolved` event both record the harness.
`resolve_in` accepts `operator` or `harness`. The public `apply` and
`resolve` stay operator-only.

**Identity checks** (`_stale_binding_refusal`). "Only a stale revision"
means all of the following:
- The binding exists and its `scope_hash` differs from the node's
  current one. Otherwise the result is `not_stale`.
- The node is an open roadmap node.
- The execution node is unchanged: `binding.execution_node ==
  issue:<node.issue_id>`, and the binding's `project_key` is the node's
  project. Otherwise the result is `execution_node_changed`.
- The completion definition is unchanged. The stored `completion_json`
  is already canonical, and the renewal resubmits it byte for byte. The
  post-bind check requires the same execution node, the same
  `completion_json` (so the same digest), and `revision + 1`.
  Otherwise the result is `completion_changed`.
- The scope did not change except for claims drift (critique S2):
  - Its declared claims are a subset of the binding's committed claims
    snapshot. Otherwise the result is `claims_widened`.
  - `scope_hash` of the current node, with only `claims_json` replaced
    by the committed claims text, equals the binding's `scope_hash`.
    Otherwise the result is `scope_changed`. This proves project, issue,
    deliverable, authorized, optional, owner_role and acceptance are
    unchanged. It reuses `graph_lifecycle.scope_hash`. It replaces the
    earlier `not_authorized` and `unverifiable_scope` refusals.
- `bind_node_in` itself accepts the bind: the admitted issue is in the
  same project, the completion policy validates, there is no claim
  overlap, and the revision CAS holds.

The hash needs the exact `claims_json` text that was bound. The binding's
own `claims_json` is a normalized list that other code reads, and its
`completion_json` is compared byte for byte, so neither column can carry
it. Instead, `bind_node_in` now also records the node's raw
`claims_json` as `scope_claims_json` in the payload of the
`work_graph.binding_changed` event it already journals. No table or
column was added. `_committed_claims_texts` uses that value only when the
event's revision equals the binding's revision. For bindings made before
this change, it falls back to the binding's claims snapshot text, which
is exactly right when the plan wrote claims in that canonical form. If
neither candidate reproduces the bound hash, the result is
`scope_changed` and the hold stays. This is conservative.

**Replay.** Replay after a renewal is a no-op. The binding's scope hash
matches again, so readiness is permitted and the renewal is never
entered. A direct call answers `not_stale` with zero writes. Replaying a
refused (real scope change) wake writes nothing either: the renewal
refuses before any write, and `wake.graph_blocked` is deduplicated per
(wake, reason).

**Competing mutation.** An operator may run `work-graph bind` at the
same time. Both sides serialize on `BEGIN IMMEDIATE`, and the CAS is
`bind_node_in`'s `expected_revision`.
- If the operator commits first, the binding is no longer stale. The
  wake proceeds and no receipt is written.
- If the automatic renewal commits first, the operator's bind (still
  carrying revision 1, the same executor and completion) matches the
  identical-binding early return in `bind_node_in` and changes nothing.
  No revision 3 is created.
- If a revision moves between the stale read and the CAS,
  `bind_node_in` refuses `binding revision changed`. The renewal's
  savepoint rolls back everything it wrote, including `bind_node_in`'s
  identity backfill. No receipt is written and the hold stays.

**Refusal.** Any refusal writes nothing: every check runs before the
savepoint, and a bind refusal rolls the savepoint back. The original
`STALE_BINDING_REASON` refusal is returned unchanged. The wake stays
`graph_blocked`, the deduplicated journal stays as it is today, and any
filed decision stays pending for the Coordinator.

**Tests.** `tests/test_stale_binding_renewal.py` uses a migrated DB,
project `demo`, issue `ENG-563` and node `roadmap:infra563-scope-alias`.
It covers:
- An unchanged node is renewed through `register_wake` and the wake is
  claimed.
- The release-pass renewal resolves this wake's filed decision (not
  another wake's), and the next registration claims.
- A relinked issue, a changed deliverable, an added `optional` flag,
  widened claims, or revoked authorization each keep the hold with zero
  writes, including on replay (`scope_changed` for the scope fields).
- `test_cleared_acceptance_is_a_scope_change_and_holds` (S2).
- `test_committed_scope_text_unchanged_is_proven_and_renewed` (S2): a
  node carrying deliverable and acceptance text whose only drift is the
  claims renews.
- `test_release_renewal_records_the_harness_as_the_resolving_actor` (S1).
- `test_no_renewal_while_the_system_hold_is_set` (N3).
- A replay after a renewal writes nothing.
- An operator renewal first leaves nothing for the automatic renewal.
- An operator renewal after the automatic one is a no-op.
- A revision that moves under the renewal loses the CAS with zero
  writes.

**Open.** The general decision auto-resolve belongs to slice A. This
slice resolves only the one `graph_blocked` decision its own renewal
provably cured.

## Part 3: board/explain surface pending operator decisions

Motivating case: Linear issue 1ALL-3025's candidate sat eight hours behind
`wake.graph_blocked`, which filed Coordinator decision `750c6845`, and
nothing surfaced it -- `explain issue` printed `"no supported command; ask
the Coordinator"` instead of naming the actionable decision.

### What changed

* `explain.py` gained a `PendingDecision` fact (`decision_id`, `issue_id`,
  `category`, `question`, `answer_command`) and a read-only per-project
  query in `load_project_facts`, scoped by
  `operator_decisions.GATING_PENDING_DECISION_SQL` -- the existing
  blocking-vs-non-gating predicate built from
  `NON_GATING_DECISION_CATEGORIES`. A non-gating decision (for example
  `response_watchdog_uncertain` or `lead_binding_lost`) is never read as a
  blocker and never appears on the board or in `explain`.
* `derive_next` now checks `facts.decisions` right after the existing
  fence loop (same placement priority as the `project_pause` fence): a
  pending gating decision returns `NextAction("blocked", ..., None,
  "operator_decision_pending", decision_id=...)`, unconditionally
  overriding whatever the admission/review/wake state would otherwise
  have derived.
* `refusals.py` gained one new registry entry, `operator_decision_pending`,
  following the `project_paused` precedent exactly:
  `operator_action="answer"`, `decider="operator"` (default). Its `clear`
  template renders the real `apply_operator_decision` `hermes-command`
  intent with the concrete `decision_id` filled in, and is rendered through
  `operator_only_text(...)` -- so it reads as the Coordinator/operator's
  answer command, never as an unconditional agent "Next" step. `board` and
  `stuck` both already treat `operator_action`-bearing codes as
  operator-only; no separate special-casing was needed for the new code.
* `board` (`build_board`/`render_board`) aggregates every project's
  decisions, sorted `(issue_id, decision_id)`, and prints them as
  `DECISION ...` lines at the very top of the project section, ahead of
  `FENCE` lines and every stage section.
* Critique S3: the board `DECISION` line renders its answer command
  through `operator_only_text("operator_decision_pending", ...)`, and each
  `as_dict()` decision carries `operator_only: true`. The raw command stays
  in `answer_command` for `--json` callers.
* Critique S5: decisions in `SEAT_SCOPED_WATCHDOG_DECISION_CATEGORIES`
  attach to the seat (`Seat.decisions`, matched on cell and session).
  They show on the `Seats:` line and in the JSON `seats[].decisions`, and
  they never block the issue they guessed. `derive_next` checks the
  admission's terminal state before pending decisions, so a done issue
  reads `done`.
* `ProjectBoard.as_dict()` and `IssueExplanation`/`NextAction` both gained
  a `decisions`/`decision_id` field so `--json` callers get the same
  information as the text renderer.
* Nothing in `operator_decisions.py` was touched -- the new code only
  reads `GATING_PENDING_DECISION_SQL` and `NON_GATING_DECISION_CATEGORIES`
  that module already exports. Decision raise/resolve logic and the
  work-graph binding code (slice C) are untouched.

### Tests

`tests/test_explain.py` gained a `_decision(...)` seeding helper and three
new tests, all driven through the real CLI (`board --json`, `explain issue
--json`) against a migrated `Database.open` fixture:

* `test_board_lists_the_blocking_decision_at_the_top_with_its_answer_command`
  -- a `coordinator_action` graph_blocked-shaped decision is the board's
  first `DECISION` line, with the exact `apply_operator_decision` answer
  command, and the same decision blocks the issue in the `blocked`
  section.
* `test_non_gating_decision_is_not_listed_as_a_blocker` -- a decision in
  `NON_GATING_DECISION_CATEGORIES` never appears in `board["decisions"]`,
  never blocks the issue, and the issue's own next command (a normal
  `candidate submit`) is unaffected.
* `test_seat_scoped_watchdog_decision_is_on_the_seat_not_the_issue` (S5):
  the seat-scoped decision is on the seat and does not block its issue,
  and a done issue with a gating decision derives `done`. The first board
  test also checks `operator_only` and the operator-only DECISION line
  (S3).
* `test_explain_names_the_pending_decision_id_and_command` -- `explain
  issue` names the decision id, category and question, and includes the
  exact operator answer command in its reason text.

`tests/test_refusals.py::test_pending_reasons_are_one_line` was updated
from `len(REFUSALS) == 43` to `44` for the one new registered code (its
parametrized `test_every_registered_clear_parses_or_is_a_retry` picks the
new entry up automatically and validates it against the real CLI parser
and `ApplyOperatorDecisionCommand`).

### Caveats

* The three INFRA-550 correction refusal codes (`correction_changed`,
  `correction_closed`, `correction_reserved_by_candidate`) were
  unregistered at base `c4d18457`. Commit `b22ebf91` registered them, and
  `tests/test_refusals.py` passes.
* `operator_decisions.issue_has_gating_pending_decision` and
  `gating_pending_for_issue` still gate dispatch by a seat-scoped
  decision's guessed `issue_id`. That behavior is from before this change
  and is left as it was. Only the board/explain display moved to the seat.

## Correction e8be1591

Commits land on top of reviewed sha `93b7ee3a` (no rebase).

### Packet 1: no wakes for watchdog decisions; the rest are coalesced

**Entry points.** `hermes-command apply_operator_decision` and
`OperatorDecisions.withdraw_request_in`/`settle_moot_decisions`, all
reaching `DecisionInbox.resolve`; the daemon's `DecisionInbox.reconcile`.

**State change.** `resolve` and `reconcile` skip every category in
`LANELESS_DECISION_CATEGORIES | RESPONSE_WATCHDOG_DECISION_CATEGORIES`.
They return `woke=False` and write no `lead_terminal_wakes` row. A
watchdog decision describes a seat or harness condition, so no lead has
work to resume when it resolves.

Any other resolution still commits its own `decision:<id>` wake. The
coalescing choice: after that commit, every OLDER `decision_resolved`
wake for the same (project, cell, session) that is still `pending` AND
unseen is CAS-moved to `superseded` in a second transaction. "Unseen"
means no non-superseded `lead_intake_deliveries` row and no
`published`/`acked` `channel_events` row for it (`packet_id = wake_id`,
kind `HERMES_WORK_READY`). The CAS
(`WHERE wake_id = ? AND state = 'pending' AND <unseen>`) repeats that
check. One `lead_wake.coalesced` event is journaled per folded row, with
`coalesced_into`.

The new wake's reason summarises every decision it carries:
`N decisions resolved [id1,id2]: line1; line2`. Each answer is carried IN
FULL (critique M1: the lead has no command to read a resolved decision
back).

The whole reason is bounded at 8192 characters (N2). Past that, the
OLDEST whole lines are dropped, never the newest and never part of one,
and are named as `K earlier resolutions: see decision ids a,b; `. The
bracketed id list always names every carried decision, so a later fold
still carries the dropped ones by id. Ids carried by an already-coalesced
wake are read back from its bracketed list, so chains stay complete. A
lone decision keeps the original single-decision reason.

A pending wake left over for a wakeless (watchdog/laneless) decision,
committed before packet 1(a), is superseded like any other, but its id
and answer are not carried (S3).

This reuses the existing `turn_key`/supersede shape and adds no table.
A separate event type is used, not `continuation.stale_superseded`,
because the orientation projection reads that event as an abandoned
continuation.

**Identity checks.** Only `pending` and unseen rows fold. A `signaled`
or `delivered` wake, or one intake has claimed, offered or delivered, or
the hub has published, may already be on the lead's screen, so it is
never rewritten.

**Crash and competing mutation (S2).** The commit of the new wake and
the supersede of the older ones are TWO transactions, not one.

* A refused commit (a decommissioned project) supersedes nothing, so
  nothing is lost.
* A crash between the two leaves the older wakes pending beside the new
  summary, which already repeats their lines. The lead may see those
  lines twice: a duplicate, never a loss. It self-heals: the next
  resolution for the seat folds every still-pending, unseen row (the new
  one included), and delivery retires the rest as usual.
* An older row that intake offers, or the hub publishes, between the
  read and the CAS misses the CAS and keeps its own delivery. That too
  only repeats a line.

**Replay.** Each decision keeps its own `decision:<id>` row (superseded
rows still exist), so `reconcile` recognises it and commits nothing
again. The channel_hub publish pass and `lead_intake.tick` already
retire channel events and intake deliveries for non-pending wakes.

### Packet 2: the Next line for a pending decision

`NextAction.line` for `operator_decision_pending` is now the
operator-only text, never `NO_COMMAND`:
`operator decision: answer only on operator instruction (<apply_operator_decision command naming the decision id>)`.
The same text appears in `explain issue`, the `board` Blocked section and
`stuck`.

### Packet 3: the renewal refusal is carried

**Entry points.** `CodexMerger.register_wake` and `admit_wake`, through
`_readiness_and_renewal_in`. The public `review_readiness_renewing_in`
keeps its signature and returns only the readiness.

**State change.** When the automatic renewal renews nothing, the first
refusing `StaleBindingRenewal` becomes
`auto_renewal: {node_id, refusal, revision}` on the
`wake.graph_blocked` event payload. `revision` is the binding's current
revision. The event is still written once per (wake, reason) in the
same transaction; there are no other writes.

**Refusal code.** The new code `binding_renewal_required` is registered.
The name `stale_binding` was already taken by `issue_targeting`'s
residual link code. Its clear is
`hermes-orchestrator work-graph bind --node-id {node} --execution-node issue:{issue} --completion {completion} --expected-revision {revision}`.

The real CLI flags are `--node-id`/`--execution-node`, and `--completion`
is required, so the clear passes the binding's own stored completion JSON,
shell-quoted. The clear is marked a Coordinator decision (re-scoping),
never an agent command.

**Surface.** `explain.load_project_facts` reads roadmap aliases that the
graph parks on `STALE_BINDING_REASON` (two reads, and none when no alias
is parked). It records each as `IssueFacts.stale_bindings` with its
current revision and the newest journaled refusal.

`explain issue` prints a `binding ... stale at revision N (auto-renewal
refused: R): Coordinator decision: <bind command> is Coordinator-only`
line, and `derive_next` appends it to the reason. That reason is what
`board` shows. A live stage that has neither a blocking code nor a
command becomes `blocked`/`binding_renewal_required`, and `stuck`
renders it with the node, revision and completion filled in.

### Packet 4: board and withdrawal loose ends

1. `build_board` lists decisions only for admitted, non-terminal issues.
2. The board question is cut with `_short(..., 100)`.
3. Decisions are ordered by `(urgency, recorded_at, decision_id)`, the
   inbox's own order.
4. The public `withdraw_request` accepts only
   `NON_GATING_DECISION_CATEGORIES`. Only `withdraw_request_in` (the
   harness sweep) accepts `HARNESS_WITHDRAWABLE_CATEGORIES`.
5. The `response_watchdog_uncertain` dedupe key uses the delivery's OWN
   issue, read from `lead_corrections`/`lead_terminal_wakes`/
   `lead_assignments` by packet id. A control operation or seat packet
   has no issue of its own, so its key is seat-only. The displayed
   `issue_id` still falls back to the seat's newest assignment.

### Tests

* `tests/test_decision_inbox.py::TestBoundedResolutionWakes`
  (the first four cover the critique fixes):
  * `test_two_long_answers_coalesce_in_full` (M1)
  * `test_an_oversized_summary_drops_whole_oldest_entries_by_id` (N2)
  * `test_a_pending_wake_already_offered_or_published_is_never_folded`,
    parametrized over an intake `offered` delivery and a hub `published`
    channel event (S1)
  * `test_a_leftover_watchdog_wake_is_superseded_but_not_carried` (S3)
  * `test_resolving_watchdog_decisions_commits_no_wake`
  * `test_reconcile_over_rejected_watchdog_rows_commits_no_wake`
  * `test_two_builder_questions_for_one_session_yield_one_undelivered_wake`
    (also covers three questions: one pending wake, superseded rows and
    coalesced events)
  * `test_a_delivered_wake_is_never_folded_and_other_seats_stay_apart`
* `tests/test_operator_decisions.py::TestWatchdogDecisionsWakeNobody`:
  * `test_apply_operator_decision_on_watchdog_rows_commits_zero_wakes`
    (real `hermes-command` CLI)
  * `test_public_withdraw_request_refuses_a_gating_watchdog_category`
* `tests/test_explain.py`:
  * The board and explain decision tests now assert the operator-only
    Next line, which names the decision id and `apply_operator_decision`.
    This is the 1ALL-3025 `750c6845` shape.
  * The seat test asserts that a Done issue's decision is not on the
    board.
  * `test_board_decisions_are_truncated_and_ordered_by_urgency_then_age`
* `tests/test_stale_binding_renewal.py`:
  * The parametrized real-scope-change test asserts `auto_renewal` for
    every refusal (`execution_node_changed`, `scope_changed`,
    `claims_widened`).
  * `test_scope_changed_refusal_reaches_explain_as_the_exact_bind_command`
    checks that the refusal is on the event and that `explain issue`
    prints the bind at the current revision (4). The command is parsed
    with the real CLI parser.
* `tests/test_response_watchdog_decision_dedupe.py`: the repeated-look
  test now changes the seat's newest assignment between looks and still
  gets one row, keyed by seat only.
* `tests/test_refusals.py`: `len(REFUSALS)` goes from 47 to 48, and
  `_concrete` fills `<revision>`.

### Caveats

* Only `pending`, unseen resolution wakes fold. A wake that is
  signaled, offered by intake, or published by the hub stays separate.
* The summary cap counts characters, not bytes, and a single answer
  longer than the cap is kept whole, so that one reason can exceed it.
* `reconcile`'s count still counts each committed row, including one
  that a later row in the same pass folds.
* An explain Next line whose stage is already blocked by another code
  (for example `review_without_wake`) keeps that code's line. The bind
  command still appears on the `binding` line and in the reason.
* `merger_turns.py`'s advisory `_journal_graph_blocked` never renews, so
  its events carry no `auto_renewal`.

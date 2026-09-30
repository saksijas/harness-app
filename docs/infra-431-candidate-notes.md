# INFRA-431 — waiting for the open-PR slot is not a delivery attempt

Rebased from `prep/queue-wait-is-not-an-attempt` (`8207f992`) onto
`main` at `a11ce133` (INFRA-429).

## The contract

`wake_deliveries.attempts` means **"delivery was tried and failed"**
again. The one hand-back that means "the queue is working as designed" —
publication answering `open_pull_request_occupied`, i.e. another pull
request holds the project's single open slot — releases its claim
**without touching the counter**. Every other hand-back counts exactly
as it did before.

That matters because `candidate-withdraw` refuses `wake_attempted`
whenever `attempts != 0` (`candidate_withdrawal.py:1143`), and each
waiter is re-claimed and handed back roughly every 90s. Live rows reached
`attempts` of 43, 44, 73 and 83 purely from waiting (INFRA-408, 409, 395,
399, 412, and INFRA-423's candidate `d8fa8b81`, whose withdrawal was
refused and whose duplicate then had to consume a review turn). The
supported way to pull a stale queued candidate was unusable.

No new table, no new column, no new command, and the single open-PR
policy, the ~90s cadence and the `attempts = 0` precondition are all
untouched — the issue's stated boundary.

## What changed

Three files, ~20 lines of behaviour:

1. `CodexMerger.record_wake_attempt_failed` (`codex_merger.py:5265`)
   takes `attempted: bool = True` and adds `1 if attempted else 0` to
   `attempts`. The release itself — the CAS on
   `(state='claimed', claim_token=?)` returning the row to `pending`,
   clearing `claim_token`/`claim_expires_at`, stamping `updated_at` — is
   byte-for-byte the same statement.
2. The `ChannelStore` protocol (`codex_queue.py:542`) carries the new
   keyword, defaulted so all ~15 existing call sites are unchanged.
3. `_publication_refusal` (`reviewer_delivery_preflight.py:152`), the one
   place a publication hand-back is decided, passes
   `attempted=outcome.reason != "open_pull_request_occupied"` on the
   `pending` branch (`:234`). The `refused` branch (terminal,
   `record_wake_publication_refused`) and the GitHub-exception branch are
   untouched.

Because `_publication_refusal` is the single decision point, the same
rule reaches every caller that can hit an occupied slot: the inline
`candidate submit` / `candidate-ready` publication, `SeatReviewDriver`'s
publication walk and release pass, `MergerTurnService.
publication_still_waits` / `release_next_candidate`, and
`MergerSession._admission_catchup`.

## Rebase: what was kept and what was dropped

`prep/queue-wait-is-not-an-attempt` (head `8207f992`) was built before
INFRA-414 merged, so it carried 414's whole stack. INFRA-414 landed on
main as the squash `0754931d` (PR #335) with follow-on corrections, and
INFRA-447 (`19f247c3`) then rewrote much of the same code. Effects were
compared file by file against main, not by patch id.

| Old commit | Kept? | Why |
| --- | --- | --- |
| `3781eae3` publication: run the walk on the seat tick | dropped | In main via `0754931d` (INFRA-414, PR #335). |
| `718c90b9` publication: walk notes | dropped | `docs/seat-publication-walk-notes.md` is on main, and INFRA-414/447 have since extended it. |
| `0bda51f2` publication: C1 seat + Codex publication step | dropped | In main via `0754931d`. |
| `129bd333` publication: I4 pacing, T1 delete the guard | dropped | In main via `0754931d`. |
| `840a2bdb` publication: I1 step over a graph-blocked head | dropped | In main via `0754931d`; INFRA-447 generalised it (`_owner_also_waits`, `merger_turns.py:540`). |
| `cd1868fe` publication: I3 one clearing text | dropped | In main via `0754931d` (`administrative_wake_delivery.py`). |
| `8451c4a8` publication: notes | dropped | Superseded on main by the same notes plus INFRA-414's later correction rounds. |
| `34024236` publication: leave a dispatched head alone | dropped | In main via `0754931d`. |
| `857889a2` publication: no publisher wired means nothing to claim | dropped | This WAS INFRA-414's candidate head; in main via `0754931d`. |
| `e5f4db28` queue: slot-occupied hand-back counts no attempt | **kept** | The only source change main lacks. Cherry-picked; auto-merged into INFRA-447's `_publication_refusal`, which now also returns `occupied_heads`. |
| `6f2e75f7` queue: pace the Codex catch-up step before the walk | dropped | Same code, already on main: INFRA-414 correction `17eebe04` stamps `_last_catchup_at` first thing in the loop (`merger_session.py:1160`), with its own unit test on main. |
| `a6e01544` queue: tests (no attempt, still withdrawable) | **kept** | Applied to main's test file; see below. |
| `1ff8831d` queue: tests (catch-up pacing, seat-gone shape) | **kept** | Applied; the catch-up test now pins 431's counter on main's already-paced code. |
| `23e889c3` queue: notes | dropped as a commit | Content folded into this file instead of re-expanding INFRA-414's notes page. |
| `8207f992` queue: notes + formatting | partly kept | The two `_seat_driver(...)` line-wraps are in; the notes are folded into this file. |

Nothing was resolved `--theirs`/`--ours`: the one source cherry-pick
auto-merged, and the three test hunks that conflicted with main's landed
behaviour were rewritten by hand (see **Adapted, not weakened**).

## Review contract

One changed operation: **release a claimed candidate wake after a
publication hand-back**.

- **Entry point.** `_publication_refusal`, reached from
  `claim_for_delivery` on every candidate delivery. Its production
  callers, all exercised in tests: the `candidate submit` and
  `candidate-ready` CLI handlers (inline publication at emission),
  `SeatReviewDriver.tick` (the daemon maintenance tick's publication
  walk and release pass), and `MergerSession._admission_catchup` (the
  Codex-routed maintenance tick). No new entry point.
- **State change and side effects.** One `UPDATE wake_deliveries` in one
  `self._database.transaction()`: `state='claimed' -> 'pending'`,
  `claim_token`/`claim_expires_at` -> `NULL`, `updated_at` stamped,
  `attempts` + 1 **or** + 0. No event is emitted by this method (callers
  emit `wake_admission.retry_pending` where they already did), nothing
  external is called, no other table is touched. `attempts` is the only
  column whose written value changed.
- **Identity and revision checks.** The `WHERE` clause is unchanged and
  exact: `project_key`, `event_id`, `state = 'claimed'` and
  `claim_token = ?`. The claim token is the compare-and-set: a wake
  re-claimed by another pass is not released by a late caller. `attempted`
  is derived from the publisher's own typed `outcome.reason`, never from
  a timestamp, a row order, or "whatever is open now".
- **Retry and recovery.** Replay is the point: a candidate may wait for
  the slot indefinitely, and each pass claims, asks GitHub, and releases
  with the counter unmoved — so the state converges instead of drifting.
  A crash between the GitHub read and the release leaves the row
  `claimed`; that is pre-existing and recovered by the existing claim
  expiry (`claim_expires_at`), not by this change. A competing mutation
  (another pass re-claimed the wake) loses the CAS and writes nothing.
  The supported operations on the resulting row are unchanged:
  `candidate-withdraw` for the Builder and
  `wake-deliver-administrative` for delivery.
- **Refusal behavior.** This operation is a release, not a mutation that
  can refuse. The refusals around it keep their typed reasons:
  `_publication_refusal` still returns
  `publication_pending:open_pull_request_occupied` (with INFRA-447's
  `occupied_heads`), and `candidate-withdraw` still refuses
  `wake_attempted` — now only when a delivery really was attempted.
  A genuinely permanent refusal still goes to
  `record_wake_publication_refused`, untouched.

### Applicable cases

| Case | Test | Through |
| --- | --- | --- |
| Normal success (occupied slot) | `test_candidate_registered_while_the_slot_is_occupied_exits_zero_queued[candidate submit / candidate-ready]` | the real CLI; wake row ends `('pending', claim_token NULL, attempts 0)` |
| Duplicate / replay | `test_a_candidate_waiting_for_the_slot_counts_no_attempt_and_stays_withdrawable[bound / seat_gone]` | four paced `SeatReviewDriver.tick()` passes; the publisher is asked 8 times, both wakes stay `attempts = 0` with no claim token, `baseline-scorecard` reports 0 redeliveries |
| Follow-on lifecycle transition | the same test's second half | the Builder's real `candidate-withdraw` CLI succeeds (`kind: withdrawn`), the wake becomes `rejected`, the candidate behind it is untouched |
| The counter-case (a real failure still counts) | `test_a_publication_that_really_failed_still_counts_its_attempt[github_error / pending_for_another_reason]` | same driver; `attempts` goes 1, 2, `candidate-withdraw` then refuses `wake_attempted`, scorecard reports 1 redelivery |
| Competing mutation | `test_the_slot_still_waits_behind_a_latched_identity_ambiguous_head` (INFRA-447's) | the latched head is claimed, released uncounted and left with no claim token while every fenced wake keeps its row byte for byte |
| Interrupted external action | **skipped** | The GitHub call precedes the only write; a crash between them leaves the row `claimed` and is recovered by the pre-existing claim expiry, which this change does not touch and INFRA-404's tests already cover. |
| Stale input | **skipped** | There is no revision or sha input to stale: the only identity this operation compares is the claim token, covered by the competing-mutation row. |

All four new/changed assertions were proven **fail-before**: with the
source commit reverted, 8 of the 19 tests in
`tests/integration/test_seat_publication_walk.py`, both `test_cli`
parametrisations and the latched-head test fail.

### Adapted, not weakened

Three tests on main asserted the *old* counter behaviour. None lost an
assertion:

- `test_a_ready_channel_whose_seat_died_claims_publishes_and_hands_back`
  (INFRA-414 AC1) proved "the walk claims and hands back" by
  `attempts + 1` on the occupied tick. It now proves it by the publisher
  being asked once per wake **and** `claim_token` returning to `NULL`
  with the counter held still, and it additionally asserts that the
  *post-publication* `seat_unbound` hand-back on the next tick does
  still count one — which the old test never checked.
- `test_a_graph_blocked_head_is_stepped_over` no longer needs
  `attempts == (1 if seat == "bound" else 0)`: both parametrisations are
  now `0`.
- INFRA-447's `test_the_slot_still_waits_behind_a_latched_identity_
  ambiguous_head` expected the head to pay one attempt for its one real
  publication try. That try answers `open_pull_request_occupied`, so it
  now pays none; the assertion became "released, no claim token left
  behind" — which is what the test's own docstring already said
  INFRA-431 would mean.
- The `ChannelStore` double in `tests/test_reviewer_delivery_preflight.py`
  takes `attempted` and records it. `_publication_refusal` releases under
  `suppress(Exception)`, so a double whose signature had drifted would
  have swallowed the `TypeError` and silently skipped the release while
  the test still passed.

## Caveat

`tests/test_merger_turns.py::test_issue_scoped_retry_loads_a_not_loaded_
thread_before_proving_idle` fails on `origin/main` unchanged (INFRA-223
legacy-wake recovery; no publication path involved). Verified by
reverting this candidate's source commit and running it alone.

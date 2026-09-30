# INFRA-493 candidate notes — retire a refused composed-target offer when the issue has settled

## 1. The defect

The Stop-hook fallback ACK (`hermes-orchestrator intake-ack`,
`LeadIntakePoll.acknowledge`) refuses a composed-target packet whose
issue has moved on (`TargetActivationRefused`, raised from
`issue_targeting.acknowledge_target_in`). The refusal correctly rolls
the whole receipt transaction back — the delivery stays `offered`
under the same token — so a *transient* refusal (a stale seat
generation, a released claim, a reclaiming lease, an occupancy limit)
stays retryable, exactly as intended.

The bug: the SAME zero-writes refusal also fires when the refusal is
not transient at all — the issue itself left every state a composed
target can ever transition (`done`, or `review`/`qa`/... after the
issue moved past development by some other route: a hand settle,
queue-complete, or a merge that landed before the assignment even
existed). Nothing ever clears that offer. `next_offer` keeps finding
the `lead_assignments` row `published` and the `lead_intake_deliveries`
row keeps getting leased fresh every Stop, forever — three live
incidents (INFRA-392, INFRA-424, INFRA-445 in review, and separately
INFRA-434) all needed the Coordinator to supersede the rows by hand.

## 2. What I searched for, and what I found

Per `docs/review-contract.md` §5 ("prefer an existing pattern already
proven ... before approving a new mechanism"):

* **Terminal retirement of a live `lead_assignments` row already
  exists**: `LeadAssignments.retire_terminal_in` (`lead_assignments.py:655`)
  compare-and-sets a `published`/`acknowledged` row straight to
  `superseded` and journals `assignment.retired_terminal`. It is
  already used by `terminal_ownership.settle_issue_ownership_in` (once
  a review is proven merged) and by `project_decommission.py` (project
  teardown). This is the exact mechanism the issue's own comment
  (correction e315040e) points at, and it is what I reuse — no new
  table, state, or column.
* **Superseding a non-terminal `lead_intake_deliveries` offer row
  already exists**, in the opposite direction: `ChannelHub._acknowledge`
  (`channel_hub.py:3768-3780`) supersedes a Stop-hook delivery row once
  the CHANNEL settles the same `(kind, packet_id, session_id)` first —
  same `UPDATE ... SET state = 'superseded' ... WHERE state NOT IN
  ('delivered', 'superseded')` shape, which I reuse verbatim for the
  reverse case (the Stop-hook's own refused ACK retiring its own row).
* **The "is this issue still one a composed target can transition"
  predicate already exists**, duplicated nowhere else: it is exactly
  the condition `acknowledge_target_in` raises
  `TargetActivationRefused` from (`issue_targeting.py`, previously
  inline at the raise site). I lifted the inline condition into
  `issue_targeting.composed_target_issue_is_stale(state)`, still used
  at the original raise site (unchanged behaviour there). This is the
  "distinguish by durable state, not by message text" requirement for
  telling a stale refusal apart from every OTHER refusal shape at all
  (a stale seat generation, a released claim, an occupancy limit): the
  caller never parses `str(refused)`.
* **Retirement itself needs a NARROWER predicate than "stale", and an
  existing one already exists for exactly that narrower set**:
  `project_driver.TERMINAL_ISSUE_STATES` (`{done, cancelled}`) — see
  §5, the pre-submit correction that found retiring on the wider
  `composed_target_issue_is_stale` set (which also includes `review`/
  `qa`/`post_merge_acceptance`) stranded the assignment's own work
  claim. I did not invent a second "done-shaped" predicate for this —
  `TERMINAL_ISSUE_STATES` is the codebase's own existing vocabulary
  for "genuinely finished, nothing will settle it again" (already used
  by `work_context.py`, `dashboard_sources.py`, `graph_lifecycle.py`,
  `project_work_graph.py`).
* **No existing backoff/throttle mechanism** for a genuinely transient
  refusal (the INFRA-379/8d8a7f35 shape) exists in this codebase for
  the intake-poll path, and none is added here — a transient refusal is
  already retryable-with-zero-writes exactly as before, and the issue's
  boundary is "retire the delivery inside the same refusal path", not a
  new queueing mechanism. Flagged as a caveat below.

## 3. The fix

* `issue_targeting.py`: the raise site's inline condition is replaced
  by a call to the new `composed_target_issue_is_stale(state)`
  (returns `True` when `state is None` or `state` is neither
  `_ADMITTED_STATES` (`queued`, `blocked`) nor `in_development`). Same
  message, same behaviour — a pure extraction.
* `lead_intake.py`: `LeadIntakePoll.acknowledge` now wraps its existing
  transaction body (unchanged, split into `_acknowledge_in_transaction`
  only so the wrapping needs no extra nesting) in a `try`/`except
  TargetActivationRefused`. On that exception, `_retire_stale_composed_offer`
  runs in a **fresh** transaction (the original one already rolled
  back and left nothing durable), re-reads the assignment row itself
  (scoped to `state = 'published'` — see §5 LOW), and re-reads
  `admitted_issues.state` for its issue. Only when that state is
  `done`/`cancelled`/absent (`state is None or state in
  TERMINAL_ISSUE_STATES` — see §5 HIGH) does it call
  `LeadAssignments.retire_terminal_in` (assignment `published` →
  `superseded`, `assignment.retired_terminal` journaled with `reason =
  "terminal:issue_settled:<state>"` — the visible reason) and
  supersede the matching `lead_intake_deliveries` row. `review`/`qa`/
  `post_merge_acceptance` are left untouched — see §5. The original
  `TargetActivationRefused` is always re-raised unchanged, so
  `hermes-orchestrator intake-ack`'s existing refusal message and exit
  code 1 are untouched — only the durable side effect changes.
* No CLI change was needed: `cli.py::_intake_ack` already catches
  `TargetActivationRefused` and prints the refusal; the retirement is a
  side effect of the `LeadIntakePoll.acknowledge` call it already makes.

## 4. Review contract per changed operation

### `LeadIntakePoll.acknowledge` (fallback `intake-ack`)

**Entry point.** `cli.py::_intake_ack` (the `intake-ack` CLI
subcommand) — the only production caller of
`LeadIntakePoll.acknowledge`.

**State change and side effects.** Unchanged on success (one
transaction: delivery CAS to `delivered`, the composed activation or
plain ack, control-operation/`wake` settle). NEW on a terminal
refusal, in a SEPARATE transaction opened only after the original one
rolled back: `lead_assignments.state` `published`/`acknowledged` →
`superseded` (`assignment.retired_terminal`), and the matching
`lead_intake_deliveries` row `state` → `superseded`. On a transient
refusal: zero writes, exactly as before.

**Identity and revision checks.** The exact `(session_id, packet_id,
offer_token)` triple for the delivery CAS (unchanged). The retirement
re-reads the assignment row scoped to `state = 'published'` (so a
concurrent legitimate ACK that already moved it to `acknowledged`
between the two transactions is never retired — §5 LOW) and the
issue's own current `admitted_issues.state` by the exact `(issue_id,
project_key)` the assignment row itself names — never the refusal's
message text, never a cached/stale read from before the refused
attempt.

**Retry and recovery.** A transient refusal stays retryable under the
same offer token, unchanged. A terminal refusal is retired for good;
a retry of the same token now returns `False` ("unknown, superseded,
or already delivered") rather than raising again. A fresh composed
target (a new `lead_assignments` row) is the supported path back to a
live offer if the issue becomes eligible again — the daemon's ordinary
dispatch, not this operation.

**Refusal behavior.** Typed `TargetActivationRefused`/`IntakeRefused`
exceptions, unchanged text, unchanged exit code. Zero writes for a
transient refusal; for a terminal refusal, the retirement writes
described above are the expected durable diagnostic (an
`assignment.retired_terminal` event with a visible reason), not a
forbidden write.

**Cases tested (through `hermes-orchestrator intake-ack`,
`tests/test_cli.py`, and the `LeadIntakePoll.acknowledge` unit level,
`tests/test_lead_intake.py`):**

* Normal success — pre-existing coverage, unchanged.
* Stale input / terminal (settled-for-good) refusal ✅ — NEW:
  `tests/test_cli.py::test_intake_ack_of_an_idle_dispatched_target_retires_offer_for_a_done_issue`
  (through the CLI) and
  `tests/test_lead_intake.py::test_fallback_ack_of_a_composed_target_retires_the_offer_when_the_issue_has_settled[issue_moved_to_done]`
  (through `LeadIntakePoll.acknowledge` directly) — issue `done`,
  refusal returned, `lead_assignments` and `lead_intake_deliveries`
  both `superseded`, exactly one `assignment.retired_terminal` event,
  no re-offer on the next poll, a retry of the same token is a no-op,
  and restoring the issue to `queued` does not resurrect the retired
  offer.
* Stale input / terminal-but-not-yet-settled refusal ✅ — NEW (§5
  HIGH):
  `tests/test_lead_intake.py::test_fallback_ack_refusal_while_in_review_leaves_settlement_to_retire_it`
  — issue `review`, refusal returned, delivery stays `offered`,
  assignment stays `published`, its work claim stays `active`, zero
  `assignment.retired_terminal` events; then
  `terminal_ownership.settle_issue_ownership_in` (as it would once the
  review is proven merged) still finds the untouched live assignment
  and closes both it and its claim — proving nothing was stranded.
* Stale input / transient refusal ✅ — pre-existing coverage
  (`test_intake_ack_of_an_idle_dispatched_target_refuses_when_the_lease_is_reclaiming`,
  and the remaining `package_binding_removed`/`package_binding_changed`/
  `worker_binding_retired`/`worker_binding_rotated` parametrizations of
  `test_fallback_ack_of_a_composed_target_refuses_on_stale_seat_or_issue_state`)
  re-run and still pass unmodified: the offer stays `offered`, the
  assignment stays `published`, and a restore-then-retry still
  converges exactly once. This is the regression proof that a
  transient refusal is never retired.
* Duplicate/replay ✅ — a retry of a retired offer's exact token
  returns `False` with zero further writes (covered in both new
  tests above); `retire_terminal_in`'s own CAS (unchanged) makes a
  second concurrent retirement attempt a no-op.
* Competing mutation — **skipped**: the retirement's own CAS
  (`retire_terminal_in`, unchanged pre-existing code) is what
  `terminal_ownership` and `project_decommission` already rely on for
  this exact race; nothing new is added here to test again.
* Follow-on lifecycle transition ✅ — the next `next_offer` poll finds
  nothing for the retired assignment (both new tests assert this).

## 5. Pre-submit correction (2026-09-23)

Two findings on commit `fd8689ed`.

### 5.1 HIGH — retiring on `review`/`qa`/`post_merge_acceptance` stranded the work claim

**The defect.** The first cut retired on `composed_target_issue_is_stale`
— every state a composed target can no longer transition, which
includes `review`/`qa`/`post_merge_acceptance`, not only `done`/
`cancelled`. `terminal_ownership.settle_issue_ownership_in` is the
ONLY place that ever closes a live assignment's `work_claim_id`
(`WorkClaims.close_in`), and it only does so for a LIVE assignment
(`lead_assignments.state IN ('published','acknowledged')`,
`_ASSIGNMENT_LIVE_STATES`) — while `referenced_claim_ids` counts
`work_claim_id` off EVERY assignment for the issue regardless of
state. Superseding the assignment here, before settlement ever runs,
leaves its claim "referenced" (so the legacy-unassociated-claim
fallback never adopts it either) but never `retired_claim_ids` and
never a continuation, so the disposition loop's own `continue`
(`if claim_id in referenced_claim_ids: if claim_id not in
retired_claim_ids: continue`) skips closing it FOREVER once the
review actually merges. A stranded active claim blocks worktree
reclaim (`worktrees.py`'s `claim_active` obligation), skews occupancy
accounting (`execution_occupancy.py`), and leaves any replay hold on
it unreleased.

**The fix.** Retirement here is now scoped to `state is None or state
in project_driver.TERMINAL_ISSUE_STATES` (`done`/`cancelled`/absent)
— strictly narrower than the raise site's own
`composed_target_issue_is_stale`. These are exactly the states
settlement either already ran for (a real merge, closing whatever was
live at that moment) or will NEVER run for again (a hand settle,
queue-complete, or a merge that landed before this assignment even
existed) — retiring there strands nothing settlement would otherwise
have reached, because nothing else is ever coming. For `review`/`qa`/
`post_merge_acceptance`, the refusal now changes nothing at all: the
assignment (and its claim) are left exactly `published`, so
settlement's own epoch-scoped retirement finds and closes both,
correctly, once the review is proven merged.

**Test.**
`tests/test_lead_intake.py::test_fallback_ack_refusal_while_in_review_leaves_settlement_to_retire_it`
— see §4's cases-tested list above.

### 5.2 LOW — the retire lookup now excludes a concurrently-acknowledged assignment

**The defect.** `_retire_stale_composed_offer`'s initial `SELECT
issue_id, project_key FROM lead_assignments WHERE assignment_id = ?
AND session_id = ?` had no `state` filter, so an assignment a
DIFFERENT, legitimate ACK (e.g. the channel path) acknowledged for
real in the window between this ACK's own failed transaction and this
retirement's fresh one would still match — genuine live work,
mis-identified as a stale offer to retire.

**The fix.** `AND state = 'published'` added to that SELECT: only an
assignment still in the EXACT state the failed ACK found it in is
ever a retirement candidate.

## 6. Caveat / deferred (not in this candidate's scope)

* The transient case (INFRA-379/8d8a7f35's "not activatable ... right
  now") is left exactly as it already behaved: retryable, zero writes,
  offered again on every Stop. The issue's boundary text asks that it
  "wait/back off rather than block every Stop"; no backoff/throttle
  mechanism exists in this codebase for the intake-poll path today, and
  building one is a distinct enhancement (a new queueing/backoff
  mechanism, which review-contract §5 asks to flag rather than smuggle
  into a bounded fix). Recorded here for a follow-up, not built.
* Comment threads on the issue also describe two related but distinct
  defects — an admitted issue staying `review` in `admitted_issues`
  after its own squash merge, and worktree-cleanup nomination missing
  issues that reach `done` by a route other than merge/queue-complete.
  Both are explicitly named "same root cause, [second/third] effect"
  by the issue's own author but are not the offer/delivery refusal
  this issue's acceptance criterion tests; out of scope here.

## 7. Verification

Run from this worktree, `/opt/homebrew/bin/uv run pytest`, one
process at a time (the host-wide pytest guard,
`` pgrep -f '^[^ ]*(uv|python[0-9.]*|Python) (run )?(-m )?pytest tests/' ``,
was honoured before each run).

| Target | Result |
| --- | --- |
| `tests/test_cli.py -k "idle_dispatch or intake_ack"` | 20 passed, 927 deselected |
| `tests/test_lead_intake.py` | 99 passed |
| `tests/test_issue_targeting.py tests/test_terminal_ownership.py` | 152 passed |
| `tests/test_channel_hub.py` | 206 passed (unaffected — same refusal message, unchanged behaviour; run before §5's correction, not re-run after since neither §5 fix touches that path) |
| `uv run ruff check` on the four changed files (`issue_targeting.py`, `lead_intake.py`, `tests/test_cli.py`, `tests/test_lead_intake.py`) | All checks passed |

No `ruff format` was run on any pre-existing file.

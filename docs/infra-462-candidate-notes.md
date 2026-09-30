# INFRA-462 — the candidate-queue-slot suite models the close-on-corrections settlement

## What this candidate is

**Test-only.** No production file is touched. The behaviour under test
is INFRA-443's, unchanged:

| behaviour | file:line |
| --- | --- |
| a `corrections_required` settlement runs the queue return AND the pull-request close | `src/hermes_orchestrator/reviews.py:4898` (`ReviewService.return_corrections_to_lead`, the two obligations at `:4920-4921`) |
| the close itself, with its outcomes and its exactly-once `review.pr_closed` marker | `src/hermes_orchestrator/reviews.py:5456` (`ReviewService.close_corrections_pull_request`) |

`tests/test_candidate_queue_slot.py` was written before that and seeded
every "the slot is occupied" scenario with a candidate in rework. Since
INFRA-443 (#368, `90d4f66c`) rework FREES the slot, so the seed no
longer occupied anything and the file failed **23 of 30** on main. The
file now seeds the occupied slot with the lane INFRA-443 deliberately
leaves open, and states the close as a test of its own.

## The two seeds

| seed | what it is | why |
| --- | --- | --- |
| `_occupy_with_an_unmerged_candidate` (`tests/test_candidate_queue_slot.py:358`) | ENG-21 publishes #501 and is **approved**, but GitHub refuses the merge (`MergeBlocked("base moved")`): the review is durably `blocked` at that head, `merge_sha` is NULL, the Reviewer is free and #501 is **open**. | The approved-but-unmerged lane is the shape that still holds the one publication slot with the Reviewer free. No corrections return happens for it, so `close_corrections_pull_request` is never reached — asserted directly: `slot.github.close_calls == []`. |
| `test_a_corrections_verdict_closes_the_pull_request_and_frees_the_slot` (`:409`) | ENG-21 publishes #501, ENG-22 registers behind it, ENG-21 is returned `corrections_required`. | INFRA-443's own behaviour, as this file's fact: one `close_pull_request` call carrying `CORRECTIONS_CLOSE_COMMENT`, #501 durably `closed`/unmerged, the deterministic `event:review.pr_closed:<review_id>` marker with `outcome="closed"`, and the waiter published on the freed slot (#502) by the settlement's own release. |

The INFRA-447 owner is therefore a **resubmission of an
approved-but-unmerged lane**, not of a corrections-returned one: the
Builder force-pushes `CORRECTED_ENG_21` onto the still-open #501 (the
rebase that answers the refused merge), so the resubmission ADOPTS #501
instead of opening a second pull request. That is what makes it the
owner of the occupied slot, which is the whole subject of those tests.

## Per-test disposition

30 tests before, 31 after. 22 needed nothing but the re-seed, 1 needed
its assertions updated, 7 never touched the seed, 1 is new.

| test | disposition |
| --- | --- |
| `test_a_corrections_verdict_closes_the_pull_request_and_frees_the_slot` | **new** — INFRA-443's close, the marker, and the next candidate taking the freed slot |
| `test_register_while_occupied_is_a_durable_pending_entry_that_publishes` | re-seeded |
| `test_replaying_the_identical_submit_while_occupied_adds_no_row` | re-seeded |
| `test_a_real_resubmit_a_minute_later_is_the_same_queued_success` | re-seeded |
| `test_a_duplicate_pending_answer_is_reported_as_already_queued` | re-seeded |
| `test_many_candidates_registered_at_once_release_in_order_one_at_a_time` | re-seeded (docstring: "sent back for corrections" → "approved but its merge is refused") |
| `test_a_submission_in_the_gap_after_the_slot_freed_publishes_at_once` | re-seeded |
| `test_the_slot_owners_corrected_head_is_never_queued_behind_its_waiters` | re-seeded (docstring: #501 closes when the resubmitted head **merges**) |
| `test_the_release_pass_walks_past_an_occupied_head_to_the_slot_owner` | re-seeded |
| `test_an_open_pull_request_with_no_journal_row_is_adopted_by_its_owner` | unchanged (never used the seed) |
| `test_a_refused_journal_row_never_fences_the_owners_corrected_head` | re-seeded |
| `test_the_same_owner_queued_behind_the_head_is_adopted_by_the_release_pass` | unchanged |
| `test_a_historical_published_row_never_jumps_the_queue` | **assertions updated** — see below |
| `test_the_release_walk_is_bounded_and_its_replay_writes_nothing_new` | unchanged |
| `test_a_waiting_candidate_publishes_when_the_slot_frees_with_codex_down` | re-seeded |
| `test_a_pull_request_appearing_before_publication_is_a_typed_wait` | unchanged |
| `test_a_crash_between_registration_and_publication_converges_on_the_tick` | re-seeded |
| `test_a_stray_second_pull_request_queues_the_innocent_submitter` | re-seeded |
| `test_a_builder_opened_pull_request_on_its_own_branch_is_adopted_and_journaled` | unchanged |
| `test_unknown_mergeability_that_becomes_a_conflict_routes_corrections` | unchanged (its subject IS a corrections verdict; it asserts nothing about the slot after it, so INFRA-443 left it green) |
| `test_a_terminal_parent_is_still_refused_while_the_slot_is_occupied` | re-seeded |
| `test_the_cli_queued_result_is_bound_to_the_durable_wake_row` | re-seeded |
| `test_two_connections_submitting_while_occupied_both_register_in_order` | unchanged (builds its own GitHub double) |
| `test_the_release_pass_delivers_the_owner_queued_22nd_of_23` | re-seeded (INFRA-447) |
| `test_publication_no_longer_still_waits_while_the_owner_is_pending` | re-seeded (INFRA-447) |
| `test_a_force_pushed_head_is_never_mistaken_for_the_owner` | re-seeded (INFRA-447) |
| `test_the_slot_still_waits_when_no_pending_wake_is_at_the_open_head` | re-seeded (INFRA-447) |
| `test_the_owner_is_reached_behind_a_pull_request_listed_first` | re-seeded (INFRA-447) |
| `test_an_owner_that_cannot_publish_either_does_not_end_the_pass` | re-seeded (INFRA-447) |
| `test_the_slot_still_waits_when_the_owner_cannot_publish_either` | re-seeded (INFRA-447) |
| `test_the_slot_still_waits_behind_a_latched_identity_ambiguous_head` | re-seeded (INFRA-447) |

"re-seeded" means exactly one line changed inside the test —
`await _occupy_with_an_unmerged_candidate(slot)` in place of
`await _occupy_with_a_corrected_candidate(slot)`. Every assertion,
every wake list, every attempt count and every outcome in those tests is
byte-for-byte what it was: the two seeds produce the same durable state
(`wakes() == [("ENG-21", "completed")]`, #501 open at ENG-21's head, the
Reviewer free), so the subject of each test is unchanged.

`test_a_historical_published_row_never_jumps_the_queue` is the one test
whose body changed, because it stages the history by hand:

- ENG-23's `corrections_required` settlement now closes #501 itself, so
  the test's own `slot.close_pull(501)` is gone and the test asserts
  `slot.open_numbers() == []` plus the journal row that stays
  `published`/#501 for ever — which is precisely the "published once,
  closed without merging" history its subject needs, now made the
  production way;
- ENG-21's #502 is held open by the approved-but-unmerged lane instead
  of by a corrections verdict.

## INFRA-447 is still real

`_owner_at_the_tail_of_a_queue_deeper_than_the_walk` is unchanged apart
from its seed: 21 non-owner wakes register ahead of the owner
(`RELEASE_WALK_LIMIT + 11`, and `RELEASE_WALK_LIMIT = 10`), the owner's
new wake is created 22nd, one more registers behind it, and the tests
still assert `len(queue) == 23` and
`queue.index(corrected.event.event_id) == 21`. Every owner-first
outcome is the same as before: `calls == [ENG-40, ENG-21]` for the
owner-first jump, the bounded `RELEASE_WALK_LIMIT` walk for the
fallbacks, the same attempt accounting, the same
`publication_still_waits` answers.

## Reviewer checklist note

`docs/review-contract.md`, section 6 ("Baselines and command chains"),
final paragraph: a candidate that changes publication-slot semantics —
when the one open pull request is opened, adopted, closed, or counted as
occupying the slot — runs `tests/test_candidate_queue_slot.py`. That
section is the one that governs test selection, and it is the canonical
human-readable contract. It is NOT part of the packaged operative half
(`prompts/review-contract.md` carries sections 1, 2 and 5 only), so no
resolved role package changes and this candidate stays test-only.

## Review contract

No operation changed, so sections 1–2 have no applicable rows: there is
no new entry point, no new state change, no new refusal. The behaviour
these tests now model is INFRA-443's, cited above by file:line, and its
own contract was reviewed with #368.

## Test runs

One process at a time, from the INFRA-462 worktree, with
`PYTHONPATH=src /Users/josystem/hermes-orchestrator/.venv/bin/python -m pytest ... -q -p no:cacheprovider --no-header`:

| selection | result |
| --- | --- |
| `tests/test_candidate_queue_slot.py` (before, on `9563c8e6`) | `23 failed, 7 passed` |
| `tests/test_candidate_queue_slot.py` (after) | `31 passed` |
| `tests/test_reviewer_delivery_preflight.py tests/test_pull_request_publication.py tests/integration/test_seat_publication_walk.py tests/test_reviews.py` | `240 passed` |
| `ruff check tests/test_candidate_queue_slot.py` | `All checks passed!` |

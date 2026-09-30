# INFRA-535 candidate notes (part A)

Part A makes live-seat account rotation finish on its own:

- A1: the barrier can prove that the RUNNING seat process uses the
  destination account, without a pane probe and without owning the pane.
- A2: an out-of-band `/login` settles an open switch instead of leaving it
  open.

All code changes are in `src/hermes_orchestrator/account_switch.py`. The
tests are in `tests/test_account_switch_live_seat.py`. Part B (stale
credential preservation, `preserved_credential_conflict`) is a separate
child and is not touched here.

## What changed

| Item | Change |
|---|---|
| A1. Running-process proof | `_run_barrier` accepts a new proof, `running_process_turn_after_store_ttl`. It needs two things. First, the seat store still holds exactly the newest mirror version, with no refresh grant. Second, the seat session's own transcript has a successful assistant turn whose prompt was recorded more than 35 s after `store_adopted`. The proof is checked once before the poll loop and on every poll iteration, so `resume` at `store_adopted` or `adoption_uncertain` completes `ok` as soon as the seat has answered one prompt. |
| A1. Reader | `SessionTranscriptPort` / `ClaudeSessionTranscripts` is a read-only file reader. It is injected like `UsageCachePort` and `SeatUsageReadPort`, and wired in `_default_factory`. It runs no subprocess and sends no pane input. |
| A1. Payloads | `account_switch.adopted` and `account_switch.adoption_uncertain` gain `running_process_turn_evidence`. `adoption_scope` is `running_process` for this proof. The existing meters proof keeps `seat_store`. |
| A2. Destination login | `_supersede_by_login` now checks the verified login UUID fingerprint. If it equals the frozen `destination_account_uuid_fingerprint` and the switch is open, the new `_complete_by_login` settles the switch as **completed**. |
| A2. Other-account login | Any other verified login keeps the existing path: `superseded_by_login`, then the `manual_login` rebind, then `abandoned`. Nothing is restored. |
| A2. Detection first | The barrier and `_journal_rollback_intent` call `_expect_seat_store` before anything else. A login is therefore detected before any rollback is journaled. `abandon` reads the seat store only when the switch's own state needs it: a pending rollback or mirror-refresh intent, or a store that is still adopted and not handed back. In those states a destination login makes `abandon` return the completed outcome, and it never restores the old credential over the login. A switch that is not adopted, or was handed back, is abandoned plainly: the store is not read, nothing is restored and nothing is rebound. |
| A2. Unverifiable login | When the seat store holds a complete credential whose account the seat probe cannot verify, `resume` still refuses `seat_store_changed` with zero writes. `abandon` now closes the switch over that login (`_abandon_over_unverified_login`, correction 0aff0246). One transaction proves the seat linkage, wins the revision CAS and re-reads the store, which must still hold exactly the detected credential. It then journals `account_switch.abandoned` with the operator's `by`/`reason`, plus `closed_over: unverified_login`, the probe's refusal reason, the live credential version and `closed_pending_intent_event_ids`. Nothing is restored and nothing is rebound. The dispatch fence lifts. This also applies when a pending rollback is what found the login: that rollback is closed by the `abandoned` row, never retried over the login. Before this correction, packet 3b's `test_pending_rollback_with_disagreeing_live_store_never_binds_or_closes` asserted that `abandon` refused there. It now asserts only the `resume` refusal, and `test_abandon_with_a_pending_rollback_closes_over_an_unverifiable_store` covers the `abandon`. |
| Receipts | `superseded_by_login` gains `switch_outcome` (`completed`, `abandoned` or `unchanged`). `account_switch.completed` from a login carries `settled_by: manual_login`, the account UUID fingerprint and the live credential version. `_completion_detail` prints a login-specific receipt. |
| Refusal text | The `adoption_uncertain` refusal names both clearing commands: `resume --switch-id …` after the seat answers one prompt, and `abandon --switch-id … --by … --reason …`. |
| Unchanged | Canonical stores, the renewal fence, the write guard, `bind`, `_preserve_seat_credential` (part B) and the meters proof. |

## A1: choice of evidence source

The proof has to show that the running process, not just the store, uses
the destination account. The client re-reads the bearer through the
credential store on every request, and its keychain cache TTL is 30 s.
The plaintext `.credentials.json` store has no cache at all; it reads the
file on every call. Both facts were read from the installed 2.1.281 and
2.1.282 bundles (see "Admitted client versions" below). So a request that *started* more than 30 s
after the store changed was necessarily sent with the mirror token. If
that request returned a real model response, then the destination account
served it. The margin used is `DEFAULT_ADOPTION_CACHE_TTL_SECONDS` (35 s),
the constant the barrier already uses for its cache window.

The transcript supplies both halves without any pane input:

- **When the request started.** The `user` entry is written before the
  request is sent. The assistant entry's `parentUuid` names it, so the
  parent's `timestamp` bounds the request start.
- **That it succeeded.** The assistant entry is only counted if it has a
  real model and is not `isApiErrorMessage`. A synthetic model (`""`,
  `<synthetic>` or missing) does not count.

Only entries whose `sessionId` is the switch's frozen `session_id` count.
Transcripts are read from `<seat_config>/projects/*/<session_id>.jsonl`
and `<session_id>/subagents/*.jsonl`. Children's turns count, because they
run in the seat's process tree against the same store. `projects` is one
of the `seat_store.SHARED_DIRECTORIES`, so it may be shared across seats.
The session-id filter is what makes this safe. Only the last 4 MiB of
each file is read.

Combining the transcript with the store check is what makes the proof
reliable. The store must still hold the mirror when the proof is read.
While it held the mirror, nothing else could have been served. A login or
rotation in between is caught first by `_expect_seat_store`.

Rejected alternatives:

- **`cachedUsageUtilization.accountUuid` / `oauthAccount`.** These never
  change on a token swap (INFRA-510).
- **Meters (`usage_shows_destination`).** Kept as a proof, but it is
  ambiguous when two accounts share a reset instant, and it cannot be
  used when the source week is unknown. The real switch d46b1c46 had
  `source_weekly_reset: null`.
- **A channel turn or `/usage` in the pane.** Needs pane input, interrupts
  the seat, and still does not name the account.
- **Process environment or `lsof`.** The token is not in the environment,
  and reading another process's open files proves nothing about the
  bearer.
- **Keychain access time.** Not readable, and forbidden.

## Operations

### 1. Barrier proof (`resume` at `store_adopted` / `adoption_uncertain`)

- **Entry point.** `python -m hermes_orchestrator.account_switch resume
  --switch-id ID` → `AccountSwitch.resume` → `_run_barrier`. Tests drive
  `resume` directly, plus one CLI test through `main`.
- **State change.** None beyond the existing path. On proof, the barrier
  continues to `adopted`, `bound` and `completed` in the existing
  transactions (cell `handoff_required`→`active`, queue clear). The only
  difference is the new payload fields. Without proof it journals
  `adoption_uncertain` as before, now with `running_process_turn_evidence:
  false`.
- **Identity checks.** The store's live version must equal the newest
  mirror version and hold no refresh token. The transcript must match the
  frozen `session_id`, and the turn must follow `store_adopted.occurred_at`
  plus 35 s. Linkage proof and the revision CAS are unchanged at the
  writes.
- **Retry/recovery.** A replay of a completed switch returns the settled
  outcome with zero writes (`_settled_outcome`). A crash before `adopted`
  leaves the switch at `store_adopted` or `adoption_uncertain`, and
  `resume` re-reads the same evidence. The proof is monotone: a turn, once
  written, stays in the file.
- **Refusal.** `adoption_uncertain` names `resume` and `abandon`. The
  budget expiring while reading the transcript counts as "not proven"
  rather than a refusal.

### 2. Login settle (`resume` / `abandon` on an open switch)

- **Entry point.** `resume --switch-id ID` or `abandon --switch-id ID --by
  … --reason …` → `_expect_seat_store` raises `_LoginDetected` →
  `_supersede_by_login` → `_complete_by_login` (destination) or the
  existing supersede (other account).
- **State change (destination).** One transaction writes:
  `account_switch.superseded_by_login` (`switch_outcome: completed`,
  closes pending intents), the seat `account_alias.bound` rebind
  (`manual_login`), the cell CAS `handoff_required`→`active`, the
  rotation-queue clear, and `account_switch.completed` (`settled_by:
  manual_login`). No store is written. No `account_switch.bound` or
  capacity rows are written: the seat holds its own login, not a mirror,
  and the rebind records the account.
- **State change (other account).** Unchanged. The marker gains
  `switch_outcome: abandoned`.
- **Identity checks.**
  - Native probe under the seat directory, then the verified-UUID rule.
  - The store is re-read after the probe, and again inside the
    transaction before and after the rows. Both reads must show the same
    version, grant version and UUID.
  - Exact seat linkage (cell, session, alias, generation).
  - Revision CAS on the switch aggregate.
  - The destination match compares UUID fingerprints, never aliases.
- **Retry/recovery.** A replay after completion returns the settled
  outcome with no writes. `abandon` after completion refuses
  `already_completed`. A competing terminal transition that wins the CAS
  first (`_SwitchSettled`) turns this into a replay of that state. An
  `abandon` of a switch whose login cannot be verified closes it
  `abandoned` (see the refusal list); a replay of that `abandon`, or a
  later `resume`, returns the abandoned outcome with zero writes. All
  rows are in one transaction, so there is no partial state after a
  crash.
- **Refusal.**
  - Unverifiable login: `seat_store_changed`, zero writes, and the switch
    stays open. The detail names `resume --switch-id …` (once the login
    verifies) and `abandon --switch-id … --by … --reason …`. That
    `abandon` now succeeds: it restores nothing over the login and
    rebinds nothing. If the store moves again before its transaction, it
    refuses `seat_store_changed` with zero writes and names `abandon`
    again.
  - Native rotation of the seat's own token before adoption:
    `source_credential_rotated` (unchanged). Its detail now names the
    `abandon` command.
  - Moved seat: `identity_mismatch`, zero writes.
  - The cell row needs no separate refusal. The linkage proof reads it
    inside the same `BEGIN IMMEDIATE` transaction as the cell update, so
    the update cannot miss. The unreachable `cell_state_changed` branch in
    `_complete_by_login` was deleted (correction 0aff0246).

### 3. Login detection before rollback

- **Entry point.** `_journal_rollback_intent` (reached from `abandon` and
  from the barrier's `no_frozen_destination_identity` rollback).
- **State change.** None of its own. It moves the existing
  `_expect_seat_store` check ahead of the `rollback_intended` event.
- **Effect.** A login is never overwritten by a rollback of the old
  credential, and no dangling `rollback_intended` is journaled first.

## Section 2 cases

| Case | Chosen? | Test |
|---|---|---|
| Normal success | yes | `test_resume_proves_adoption_from_the_seat_session_turn_without_a_pane_probe`, `test_destination_login_settles_a_store_adopted_switch_as_completed`, `test_other_account_login_settles_the_switch_as_superseded`, `test_cli_resume_settles_a_destination_login_and_prints_the_receipt` |
| Duplicate or replay | yes | second `resume` in the proof, login and CLI tests: same outcome, no new events; `test_a_destination_login_on_a_completed_switch_replays_with_no_writes` and `test_a_destination_login_after_a_mirror_completion_replays_with_no_writes` (`resume`, `abandon` and `refresh_mirror` on a completed switch write nothing) |
| Stale input | yes | `test_a_turn_of_another_session_or_an_error_never_proves_adoption` (other session, API error, turn inside the TTL window); `test_a_moved_seat_refuses_the_login_settle_with_zero_writes`; `test_an_unverifiable_login_refuses_with_zero_writes_and_stays_open`; `test_abandon_over_an_unverifiable_login_refuses_when_the_store_moves`; `test_a_login_changing_inside_the_completion_transaction_writes_nothing` |
| Interrupted external action | skipped | Neither operation performs an external write. The only external effect is the read-only identity probe, and every row lands in one transaction. |
| Competing mutation | yes | `test_a_competing_settle_during_the_login_completion_writes_nothing`: a competing `abandoned` lands while `_complete_by_login` runs, the CAS raises `_SwitchSettled`, and only the competitor's row is written |
| Follow-on lifecycle transition | yes | `abandon` after a destination login reports completed and restores nothing (`test_abandon_after_a_destination_login_reports_completed_and_restores_nothing`); cell `active` and queue cleared after both settles; `abandon` over an unverifiable login closes the switch, lifts the fence and restores or rebinds nothing, and a replayed `abandon` or `resume` writes nothing (`test_abandon_closes_a_switch_over_an_unverifiable_login`; with a pending rollback, `test_abandon_with_a_pending_rollback_closes_over_an_unverifiable_store` in `tests/test_account_switch.py`) |

A 2.1.281 transcript proves adoption through `resume`:
`test_a_2_1_281_turn_proves_adoption_through_resume`.

The reader has its own test:
`test_transcript_reader_counts_subagent_turns_and_rejects_bad_session_ids`.

## Mechanism search (section 5)

- **Transcript readers.** `child_evidence.py` already reads
  `<projects_dir>/<slug>/<session_id>.jsonl` and
  `<session_id>/subagents/agent-*.jsonl`, but only file mtimes and
  `<task-notification>` text, to judge child liveness. It has no
  request-to-response timing. `token_cost.py` globs `projects/**/*.jsonl`
  to total tokens. Neither answers "did a request start after T and
  succeed". The new reader uses the same path layout. Merging the two
  readers is a possible follow-up. It was not done here because
  `ChildEvidence` is a lead-scoped snapshot with its own cache semantics.
- **Port pattern.** The reader is shaped exactly like `UsageCachePort` and
  `SeatUsageReadPort`: a Protocol, a production class, a constructor
  kwarg, and wiring in `_default_factory`.
- **Proof vocabulary.** It extends the existing `proof` and
  `adoption_scope` fields rather than adding a state. There are no new
  tables, event types, poll loops or states. The existing barrier loop
  gains one check.
- **Login settle.** It reuses `_supersede_by_login`,
  `_journal_superseded_by_login`, `_require_seat_login_unchanged`, the
  completion cell CAS and `_rotation_queue`. The only new field is
  `switch_outcome` / `settled_by`.

## Admitted client versions

Correction 0aff0246 packet 1 admitted 2.1.281, which the live seats
max-a, max-b, max-c and max-e run (max-d runs 2.1.282). The evidence was
read read-only from the installed bundles under
`~/.local/share/claude/versions/<version>`. A Python regex found the
keychain store's `read()`, which has the shape
`if(Date.now()-r.cachedAt<TTL)return r.data; … lastReadFailure … <BACKOFF`.

| Version | Keychain cache TTL | Read-failure backoff | Admitted |
|---|---|---|---|
| 2.1.281 | `mWn=30000` (30 s) | `kHr=1000` | yes (this correction) |
| 2.1.282 | `Xzn=30000` (30 s) | `KMr=1000` | yes |
| 2.1.280 | `WNn=30000` (30 s) | `pvr=1000` | no |
| 2.1.278 | `Hxn=30000` (30 s) | `Idr=1000` | no |

In 2.1.281 and 2.1.282 the plaintext `.credentials.json` store's `read()`
has no cache; it reads the file on each call. Every TTL is at most 30 s,
which is inside the 35 s margin. 2.1.278 and 2.1.280 also qualify but were
not admitted, because no live seat runs them.

## Caveats

- The proof needs the seat to answer one prompt that starts more than
  35 s after `store_adopted`. An idle seat stays `adoption_uncertain` until
  it does. A running seat with children normally produces such a turn
  within a minute.
- The transcript JSONL shape (`parentUuid`, `timestamp`, `sessionId`,
  `isApiErrorMessage`, `message.model`) is client-internal. If it changes,
  the proof fails closed (not proven). It never proves falsely.
- The proof counts only a turn whose transcript entry records a client
  `version` in `TRANSCRIPT_PROOF_CLIENT_VERSIONS` (today
  `{"2.1.281", "2.1.282"}`; see "Admitted client versions"). A turn from
  any other or unrecorded version leaves the switch
  `adoption_uncertain`, and the uncertain event lists the versions seen
  (`running_process_turn_client_versions`). `adopted` records the proving
  version as `running_process_client_version`. To admit a new client,
  check its bundle's cache TTL against the margin and add the version.
- The supersede path still runs one native identity probe in the seat
  directory, as it did before.
- A login-completed switch has no `account_switch.bound` or capacity rows.
  Readers that need the seat's account use the `account_alias.bound`
  rebind.

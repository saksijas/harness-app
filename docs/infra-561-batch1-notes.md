# INFRA-561 batch 1: ranking and disposition notes

## Ranking methodology

`operator-tools/capability-usage-scan.py` does not exist in this checkout,
so the ranking is the checked-in, read-only helper `tests/refusal_ranking.py`
(tested by `tests/test_refusal_ranking.py`). Reproduce the table below with:

```sh
uv run python -m tests.refusal_ranking \
    --db ~/.local/share/hermes-orchestrator/state.db --ref origin/main
```

- **Pending list**: `PENDING_CLEAR` as it is at `origin/main` (the pre-batch
  base), 444 codes, read with `git show origin/main:src/hermes_orchestrator/refusals.py`.
- **Live events**: one statement on a `mode=ro` connection that cannot write:

  ```sql
  SELECT payload_json FROM events
  ```

  Each payload is decoded and walked recursively (any depth, any key) for
  an EXACT string value equal to a pending code; one event counts once per
  code. The exact-value walk avoids both a fixed-key lookup (which misses
  nested `cause` fields such as credential_renewal.py's `alias_unbound`)
  and a substring scan (which false-matches prose such as review text).
- **Literal sites**: source lines under `src/hermes_orchestrator` (the
  registry module excluded) holding the code as a `"code"` string literal
  -- raise sites, tuple entries and comparisons alike. A code carried in a
  named constant counts where its literal is.

Result on 2026-09-25 (185,086 events): 21 of the 444 pending codes have a
live hit.

| rank | code | live events | literal sites | status |
|---|---|---|---|---|
| 1 | alias_unbound | 490 | 4 | registered |
| 2 | source_identity_unverified | 490 | 1 | registered |
| 3 | owner_unreadable | 146 | 2 | registered |
| 4 | owner_stale_entry | 44 | 3 | registered |
| 5 | rejected | 35 | 33 | pending |
| 6 | no_owner | 33 | 3 | registered |
| 7 | seat_not_alive | 9 | 6 | registered |
| 8 | pull_request_publication_mismatch | 8 | 4 | registered |
| 9 | children_active | 6 | 7 | registered |
| 10 | seat_generation_stale | 5 | 11 | registered |
| 11 | already_adopted | 4 | 3 | registered |
| 12 | resume_command_missing | 4 | 4 | registered |
| 13 | reconciliation_required | 3 | 23 | pending |
| 14 | workspace_not_found | 3 | 2 | registered |
| 15 | queue_lease_inconsistent | 2 | 2 | registered |
| 16 | anchor_identity_mismatch | 1 | 2 | registered |
| 17 | no_active_lead | 1 | 11 | registered |
| 18 | not_stalled | 1 | 4 | registered |
| 19 | seat_store_changed_by_login | 1 | 7 | registered |
| 20 | session_mismatch | 1 | 7 | pending |
| 21 | system_held | 1 | 16 | registered |

The first draft of these notes claimed only 7 pending codes had a live hit
and that none of the registered codes did; that was a counting error. The
table above replaces it.

## Registered this batch (27 codes)

Literal sites as defined above. Clear kinds: *command* (the clear starts
with the command), *retry* (`retry after ...`, possibly naming a command
to re-run), *no action* (`no action needed: ...`, the state is already
the goal).

| code | literal sites | clear kind | operator action |
|---|---|---|---|
| system_held | 16 | command (`system-resume`) | resume |
| seat_unbound | 15 | command (`reviewer-seat register`) | register (Coordinator) |
| claim_lost | 12 | retry (re-run the same restart command) | |
| no_active_lead | 11 | command (`rotate-lead --cell`) | |
| seat_generation_stale | 11 | retry (re-read the generation) | |
| alias_reassigned | 7 | command (`verify-account --kind canonical --reassign`) | reassign |
| children_active | 7 | retry (`child-stop`, then re-run) | |
| seat_store_changed_by_login | 7 | no action | |
| restart_in_progress | 6 | retry (re-run the same restart command) | |
| seat_not_alive | 6 | command (`rotate-lead --cell`) | |
| resume_command_unreadable | 5 | retry (re-run the same restart command) | |
| alias_unbound | 4 | command (`verify-account`) | |
| not_stalled | 4 | no action | |
| pull_request_publication_mismatch | 4 | retry (`gh pr close`, new commit, `candidate submit`) | |
| resume_command_missing | 4 | command (`rotate-lead --cell`) | |
| account_identity_unavailable | 3 | retry (native login, then `verify-account`) | |
| already_adopted | 3 | no action | |
| no_owner | 3 | retry (channel self-heal) | |
| owner_stale_entry | 3 | retry (self-heal) | |
| seat_is_stalled | 3 | command (`restart-stalled-lead`) | |
| anchor_identity_mismatch | 2 | command (`restore-channel`) | restore-channel |
| owner_unreadable | 2 | retry (self-heal) | |
| queue_lease_inconsistent | 2 | retry (normal lease transfer) | |
| workspace_not_found | 2 | command (`builder-seats`) | |
| abandon_conflict | 1 | retry (self-heal) | |
| source_identity_changed | 1 | command (`verify-account`) | |
| source_identity_unverified | 1 | command (`verify-account`) | |

Notes on individual entries (Merger correction b433f4cd):

- **`no_owner`** is raised by the Codex channel recovery
  (`codex_merger.py` `ChannelRecoveryRefused("no_owner")`), a transient
  read miss the channel's own recovery pass retries. The same code is also
  returned by `merger_session.py` when the owner probe is not wired
  (~line 1748) or the session has no database/event store (~line 1945);
  those are runtime composition gaps that no retry clears, and the
  registry's meaning and clear say so. The first draft attributed the code
  to `MERGER_ORDINARY_REASONS` (INFRA-380); that was wrong.
- **`seat_unbound`** clears only by `reviewer-seat register`, the one
  command that creates the binding (`bind`/`rotate` re-raise it for an
  unregistered session). Proven end to end in
  `tests/test_reviewer_seat_flip.py`.
- **`seat_generation_stale`** is a retry: the refusal detail names the
  active generation, and re-running the same register/bind/rotate with it
  clears the refusal. `register` with no active registration raises it for
  any `--expected-generation`, so the clear says to omit the flag there.
- **`children_active`, `restart_in_progress`, `claim_lost`,
  `resume_command_unreadable`** are raised by the shared restart machinery
  behind `restart-stalled-lead`, `adopt-hooks` and `restore-channel`, so
  each clear re-runs whichever command refused. Where a raise site prints
  its own `clear` (restore-channel's `_restart_clear`), `annotate` puts
  that clear in the `refusal` block instead of the registry's, so a
  payload never carries two contradictory clears.
- **`seat_not_alive`** is raised only by recover-channel and
  restore-channel, which never relaunch a seat that is not running; its
  clear is `rotate-lead --cell <cell>`. When the detail says the process
  table could not be read (`channel_recovery.py:166`), the same command is
  retried first.
- **`source_identity_changed`** is not operator-only: `verify-account`
  clears the drift causes; only a canonical alias whose cause is
  `alias_reassigned` needs `--reassign --reason`, on operator instruction.
- **`pull_request_publication_mismatch`**: a resubmission is NOT enough on
  its own. The mismatched pull request GitHub opened stays open toward the
  base on another head, so the next publication parks as
  `open_pull_request_occupied` until it is closed. Proven by
  `tests/test_pull_request_publication.py::test_a_mismatched_pull_request_blocks_resubmission_until_it_is_closed`;
  the clear therefore names `gh pr list --base <base> --state open` and
  `gh pr close <n>` before the new commit and `candidate submit`. (The
  mismatch message does not carry the PR number, hence the list step.)
- **`seat_store_changed_by_login`, `already_adopted`, `not_stalled`** are
  `no action needed: ...`, and `annotate` skips success payloads
  (`achieved` or `ok` true): a lane-intent success whose `reason` is
  `already_adopted` carries no `refusal` block.
- **`no_active_lead`**: raise sites that know the cell print their own
  clear (cli.py's restore-channel handler computes one of three), and it
  takes precedence; the registry's clear is the common case,
  `rotate-lead --cell <cell>`, with `start-lane` for a project with no
  live lead cell.

## Acceptance deviation

The correction asked that the 7 live-hit codes still pending be registered
or listed here with a reason. Four were registered (`resume_command_missing`,
`workspace_not_found`, `anchor_identity_mismatch`, `no_active_lead`). Three
stay pending:

- **`rejected`** (35 live events, 33 literal sites): every live hit is a
  state value, not a refusal -- 33 are `response_watchdog.inspected`
  `decision_status`, one is `coordinator_action.resolved` `status`, one
  is `operator_decision.auto_resolved` `status`. The only enumerated raise
  site is the generic `hermes-command` result envelope
  (`hermes_tools.py:707`), whose specific code is annotated separately.
  One registry clear would misdescribe most uses, and splitting it would
  change the wire.
- **`reconciliation_required`** (3 live events, 23 literal sites): every
  live hit is `review.merged` `from`, a state value. The one raise site
  (`reviews.py` `AggregateLandRefused`) says to run `hermes reconcile`,
  and I did not verify that `hermes-orchestrator reconcile` performs the
  review-merge re-proof it needs, so I registered no command.
- **`session_mismatch`** (1 live event, 7 literal sites): its five raise
  sites (`builder_seats.py`, `channel_recovery.py`,
  `claude_seat_adapter.py` x2, `issue_targeting.py`) have different
  clears, and at the seat-adapter sites the detail does not name the bound
  session, so no single clear is correct for all of them.

`resume_command_invalid` (no live hit) also stays pending, as before.

## Test/verification notes

- `tests/test_refusals.py::test_every_registered_clear_parses_or_is_a_retry`
  is parametrized over every registered code (old and new) and already
  proves each new `clear` either parses against the real CLI (`cli.py`'s
  `_parser()` or `account_switch._build_arg_parser()`) or is a valid
  retry; `_concrete()` gained one more numeric placeholder mapping
  (`<generation>` -> `"3"`) for `--expected-generation`'s `type=int`.
- `test_infra_561_batch_1_codes_are_registered` /
  `test_infra_561_batch_1_left_pending_codes_stay_pending` (new, added
  this batch) are the traceable record of exactly which codes moved
  and which were investigated and deliberately left (updated by
  correction b433f4cd: 27 registered, 4 left pending).
- `tests/fixtures/refusal_pending_baseline.txt` had the 27 registered
  codes' lines deleted (the ratchet test only allows `PENDING_CLEAR` to
  shrink).
- `assert len(REFUSALS) == 48` in `test_pending_reasons_are_one_line`
  became `== 75` (48 + 27).

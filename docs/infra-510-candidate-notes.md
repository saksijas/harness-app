# INFRA-510 candidate notes

`account-switch` can now move a busy seat onto another enrolled account.
It admits destinations on the limits the fleet actually uses, and it can
prove adoption without a pane probe. All changes are in
`src/hermes_orchestrator/account_switch.py`. `profiles.py` only makes
`session_capacity_refusal` public (it was `_session_capacity_refusal`),
so the switch can reuse it.

## What changed

| Item | Change |
|---|---|
| 1. Helpers | `begin` no longer refuses `children_active`. The `_children_active` reader was deleted with it. A helper runs in the seat's process tree against the same credential store, so it switches with the session. |
| 2. Destination admission | `_check_destination_admissible` now judges the destination on the two all-models meters the usage census reads: `seven_day` ("Current week (all models)") and `five_hour` ("Current session") in `cachedUsageUtilization`. It refuses `destination_capped` only when one is at 100% or more and its `resets_at` is in the future. A live durable session cap on a seat running that account also refuses, because it is the same session meter. The Fable week is no longer read, so `destination_capacity_unknown` is gone: a destination with no reading is admitted. A live monthly-spend cap still refuses (Merger 11276617 P3). |
| 3. Adoption proof (**store-level**, see Merger 11276617 P1 below) | The barrier accepts the seat's own meters as proof (`usage_shows_destination`). The seat's cache must be fetched after `store_adopted`, and its all-models weekly window must reset at the destination account's instant and not at the source's. This works with a healthy pane reply, or with the probe unavailable, which is the production composition. When the probe is unavailable, the barrier first runs one native `claude -p /usage` under the seat's config dir (`SeatUsageReadPort`, production `ClaudeUsageRead`, wired in the CLI's `_default_factory`) so the meters are fresh. |
| 4. Unchanged | Identity verification (`_probe_verified`, the frozen destination UUID), preserve/rollback, the write guard `_assert_writable_seat_store`, `bind`, and INFRA-434 S1's `token_expiring_soon` refusal. |

### Why the accountUuid proof could never succeed after a switch

The native client (2.1.280; I read the bundled JS, and no account was
touched) writes the cache as
`{fetchedAtMs, accountUuid: config.oauthAccount.accountUuid, utilization}`,
and only when that `oauthAccount` UUID has not changed during the fetch.
A switch replaces only the access token. The seat's `oauthAccount` keeps
naming its original login, so after the switch the cache's `accountUuid`
names the **source** account even though the meters belong to the
destination. The existing `definitive` check compares that UUID with the
destination's. It could only succeed if the client re-fetched the
profile, which it does not do on a token swap. That explains the trial's
`usage_cache_evidence: false`, and why the operator's manual completion
recorded `supplementary_utilization_match: true`. The weekly reset
instant is the account-distinguishing fact the operator used in the trial
(max-a resets Sep 26 21:59Z, max-c Sep 28). It is compared with a 60 s
tolerance (`WEEKLY_RESET_MATCH_TOLERANCE`).

### Where the destination's meters come from (no new store)

`_destination_account_usage` reuses the existing readers. It reads each
candidate directory's `cachedUsageUtilization` through `UsageCachePort`.
It attributes directories to accounts through
`ProfileCapacityEvidence._latest_account_fingerprints` (the newest
binding) or, for an unbound seat, the login artifact. The candidates are
the destination's own directory plus every seat directory that currently
runs the destination account. The switching seat is never a candidate.
The newest read by `fetchedAtMs` wins. Attribution goes by directory,
never by the cache's own `accountUuid`, for the reason above. A canonical
directory is only **read** (a file read of `.claude.json`, as
`_read_login_account` already did). No process runs there.

### INFRA-434 S1: no native turn in a canonical store

The only new native process is the `/usage` read in
`_refresh_seat_usage`. It runs under `_probe_env("seat", source_alias)`:
the scrubbed identity environment, with `CLAUDE_CONFIG_DIR` set to the
seat's registered directory. It runs only after `_store_kind(seat_dir)`
classifies that directory as `"seat"`. `AccountRegistry` already proves
at load that canonical and seat directories are disjoint. The store it
runs against holds the switch's access-only mirror, with no refresh
grant, so the client cannot rotate or rewrite a credential through it.
This is the same read the operator census has run on seat directories
every 15 minutes. Tests:
`test_seat_usage_read_never_runs_outside_a_seat_store` and
`test_canonical_switch_on_all_models_room_proven_by_seat_meters`, which
checks the read ran with the seat dir only and the canonical store was
byte-unchanged.

## Changed operations (review contract)

### `begin` (`AccountSwitch.execute` -> `_begin`; CLI `account_switch begin`)

- **Entry point:** `python -m hermes_orchestrator.account_switch begin`,
  the watchdog's `account_switch.execute`.
- **State change:** unchanged. One `account_switch.begun` event is
  written inside the one `BEGIN IMMEDIATE`.
- **Identity checks:** unchanged (the seat linkage proof, the revision
  CAS, one open switch per cell, the rotation claim, the store and
  account in-use checks, the write guard).
- **Replay/crash:** unchanged. A crash before commit leaves nothing. A
  crash after commit resumes from `begun`.
- **Refusal:** `children_active` no longer exists. Every remaining
  refusal writes nothing.
- **Tests:** `test_begin_with_started_child_proceeds`. It uses a
  `started` and a `reserved` child, completes through `execute`, and
  leaves the child rows untouched.

### Destination admission (`_check_destination_admissible`, from `_begin` and `_verify_destination`)

- **State change:** none (read-only). The weekly reset of the read it
  used is journaled as `capacity_resets_at` on `destination_verified`,
  replacing the Fable observation's reset. `bind` still writes the same
  `fable`/`available` attestation with it (see caveats).
- **Identity:** the destination account comes from its newest binding
  or its login artifact. Meters are attributed by directory, as
  described above.
- **Replay:** `_verify_destination` re-runs it fresh on a resume that
  has not verified yet. After `destination_verified` it is not re-run
  (unchanged).
- **Refusal:** `destination_capped`, naming the meter and its reset,
  with zero writes. No reading is not a refusal.
- **Tests:** `test_destination_fable_exhausted_with_all_models_room_is_admitted`,
  `test_destination_all_models_meter_exhausted_refuses_with_zero_writes`
  (weekly and session),
  `test_destination_meter_exhausted_before_its_reset_only`,
  `test_destination_without_meter_evidence_is_admitted`,
  `test_linked_seat_all_models_exhaustion_refuses_the_destination`,
  `test_linked_fable_cap_no_longer_refuses_the_operation`,
  `test_session_cap_on_destination_refuses_until_its_own_reset`,
  `test_canonical_destination_with_exhausted_all_models_week_refuses`,
  and the CLI test `test_main_exits_one_on_typed_refusal`.

### Adoption barrier and completion (`_run_barrier` -> `_bind`)

- **State change:** on proof, one `account_switch.adopted` event with
  `proof: "seat_store_meters_match_destination"`, `adoption_scope: "seat_store"`,
  `probe: "unavailable"|"healthy"` and `seat_usage_read`. Then `bind`
  runs unchanged in one transaction and writes `account_switch.bound`,
  the seat `account_alias.bound` rebind (`reason: account_switch`, the
  destination UUID fingerprint, which INFRA-456's drift notice relies
  on), and `completed`. When nothing is proven with the probe
  unavailable, one `adoption_uncertain` event is written, now also
  carrying `usage_meter_evidence` and `seat_usage_read`. It is still
  idempotent.
- **Identity:** the frozen `destination_account_uuid_fingerprint` is
  still required. The pre-switch same-account rollback is unchanged. The
  proof compares weekly reset instants: the seat's read after
  `store_adopted`, the destination account's attributed read, and the
  source's (the seat's cache from before the write). When source and
  destination coincide, nothing is proven.
- **Replay/crash:** a completed switch's `resume` is a zero-write replay
  and runs no read. A crash after `adopted` resumes at `bind`
  (unchanged). An `adoption_uncertain` switch is recovered by `resume`,
  which re-runs the barrier and makes one fresh `/usage` read per
  attempt, or by `abandon`. A usage read that outlives the deadline ends
  the attempt as `adoption_uncertain`, never as a rollback.
- **Refusal:** `adoption_uncertain` (open, nothing rolled back) while
  the meters still show the source or cannot tell the accounts apart.
  `barrier_failed` semantics for `ambiguous`/`capped` pane answers are
  unchanged.
- **Tests:** `test_adoption_completes_when_seat_usage_read_shows_destination`
  (which also covers replay and the `account_alias.bound` rebind),
  `test_adoption_stays_uncertain_while_seat_usage_read_shows_source`
  (followed by recovery through `resume`),
  `test_meters_that_cannot_tell_the_accounts_apart_prove_nothing`,
  `test_seat_usage_read_never_runs_outside_a_seat_store`,
  `test_claude_usage_read_runs_the_census_read_in_the_given_dir`, and
  the canonical trial-shaped test. The existing
  `..._stays_uncertain_on_cache_evidence_alone` and
  `..._without_cache_evidence_is_adoption_uncertain` still pass
  unchanged (no read is wired and the destination has no read).

Cases I skipped: competing mutation is unchanged, because every write
still goes through the same revision CAS. Stale input is unchanged, with
the same linkage proof inside each transaction.

### Pre-submit critique fixes (after c97e958f)

- **F1: the source week is journaled before the write.**
  `_verify_destination` reads the seat's cache and records
  `source_weekly_reset` on `destination_verified`, before any credential
  write (`_source_weekly_reset`). The value is `None` when the cache has
  no reading, when its week has already reset, or when it was fetched no
  later than the seat's newest `account_switch.bound`, `handed_back` or
  seat `account_alias.bound` event (such a cache may describe the account
  the seat ran before). The barrier reads the source reset only from
  that event, never from the live cache. `usage_shows_destination`
  proves nothing when the source week is unknown or coincides with the
  destination's, on the first attempt and on every resume. Tests:
  `test_meters_that_cannot_tell_the_accounts_apart_prove_nothing_on_resume`,
  `test_unknown_source_week_proves_nothing`,
  `test_seat_cache_from_before_the_seats_last_binding_is_not_the_source_week`;
  distinct weeks adopt in
  `test_adoption_completes_when_seat_usage_read_shows_destination`.
  Consequence: a seat with no current cache before the switch can't be
  proven by meters. It stays `adoption_uncertain` (recoverable with
  `abandon`, or completed by an operator). Running a pre-write `/usage`
  in the seat to capture the source week is a possible follow-up.
- **F2: an exhausted adoption is capped.** After a meter match, if the
  seat's fresh read shows an exhausted all-models meter
  (`exhausted_meter`), the barrier fails through the existing rollback
  path with the reason `destination_<meter>_exhausted`. The preserved
  credential is restored and the switch abandoned; nothing is bound.
  Test: `test_adopted_destination_week_exhausted_rolls_back`.
- **F3: a destination reading from a past week is ignored.** Before the
  proof, a destination reading whose weekly `resets_at` is not after
  now is dropped. The `adoption_uncertain` event journals
  `destination_meters` (`none` / `past_week` / `current`) and
  `source_weekly_reset_known`, and the refusal text names both. A
  canonical destination that no running seat uses therefore ends
  uncertain with the reason stated. The real fix is a scratch-copy
  usage read for idle canonical accounts (INFRA-434 S4). Test:
  `test_destination_reading_from_a_past_week_is_ignored_for_the_proof`.
- **F4: the child never outlives the attempt.**
  `SeatUsageReadPort.refresh` takes `timeout_seconds`, which is the
  attempt's remaining budget. `ClaudeUsageRead` kills the child at
  `min(60 s, remaining)` and spawns nothing when no budget is left, so a
  following `abandon`/`resume` never overlaps a live read. Tested in
  `test_claude_usage_read_runs_the_census_read_in_the_given_dir` and by
  the timeout assertion in the completion test.

### Merger correction 11276617

- **P1: the meter proof is a store-level proof, and it now says so.**
  The barrier's `claude -p /usage` authenticates with the seat STORE's
  credential, the one this switch just wrote. So a match proves that
  **the seat store bills the destination account**. It does **not**
  prove the running session has re-read its credential. The session
  adopts the destination on its next credential read or restart. A
  census run in the seat directory proves the same thing, no more. The
  issue's boundary asks for exactly this (option (a)). Renamed and
  labelled:
  - The proof is now `seat_store_meters_match_destination`.
  - The `adopted` payload carries `adoption_scope: "seat_store"`. The
    accountUuid plus healthy-pane proof is
    `adoption_scope: "running_process"`.
  - The completed outcome's `detail` says the store is proven, that the
    running session adopts on its next credential read or restart, and
    that `/status` keeps the original email.
  - The `_run_barrier` docstring states the limit.
  
  The state stays `adopted`. Its only consumers are the barrier's own
  replay short-circuit and `refresh_mirror`'s "already adopted" gate.
  Both need "the store holds the destination mirror and the barrier
  passed", which a store-level proof satisfies. Test:
  `test_adoption_completes_when_seat_usage_read_shows_destination`. The
  pane is never probed and the incumbent's cache never names the
  destination, yet the result carries the store-level proof name, scope
  and detail.
- **P2: the store is re-checked right before the spawn.**
  `_refresh_seat_usage` reads the seat store immediately before
  spawning. It spawns nothing unless the store holds no `refreshToken`
  and matches the newest mirror version this switch wrote (from
  `store_adopted`, `mirror_refreshed` or `mirror_restored`, via
  `_latest_mirror_state`). A resume of an `adoption_uncertain` switch
  skips adoption, so without this check a full credential written back
  by the live process or an operator `/login` would have made the read
  a second refresh holder (INFRA-434 I1). A skip is journaled as
  `seat_usage_read_state: skipped_store_changed`. The existing
  `seat_store_changed` and login-supersede handling owns that state.
  Tests: `test_resume_skips_the_usage_read_once_the_seat_store_holds_a_full_credential`
  and `..._when_the_seat_store_version_changed`. Both fail with the
  gate removed; I checked by removing it, then restored it.
- **P3: the monthly-spend cap is kept.** Destination admission again
  refuses `destination_capped` on a live `monthly_spend` observation for
  the destination or any seat running its account. It reuses the
  profiles check, now factored into a public `monthly_spend_refusal`
  that `own_capacity_refusal` calls through the same helper, so the
  refusal text is identical. The watchdog assertion is restored in
  `test_session_cap_and_its_expiry_never_clear_monthly_spend_cap`
  through the watchdog's own `AccountSwitch`. Test:
  `test_destination_monthly_spend_cap_refuses_with_zero_writes`, with
  the cap on the destination and on a linked seat.

### Mechanism search (review contract section 5)

I searched for an existing meter store and reader
(`profile_capacity_observations`, `CapacityEvidencePort`,
`dashboard_sources.UsageProvider`, `ClaudeJsonUsageCache`, `seat_capacity`,
and the out-of-repo `usage-census.py`). The durable table records only
capped/available per Fable family and session, with no percentages, and
INFRA-434 S4 owns adding meters to it. The dashboard's reader drops
`accountUuid` and `fetchedAtMs`. So this change reuses
`UsageCachePort.read` (the switch's own port) plus the existing binding
readers, and adds no table, cache or poll loop. The existing
`_usage_reflects_destination` (a whole-dict comparison) is kept as
supplementary, as before.

## Operator note (documented, not implemented)

After a switch, `/status` in the seat's session still shows the seat's
**original login email**. The switch replaces only the access token in
the seat's credential store. The seat's `.claude.json` `oauthAccount`
(email, org, UUID) is never rewritten. Read which account a seat bills
from its `/status` -> Usage meters (the weekly reset instant), or from
the newest `account_switch.bound` / seat `account_alias.bound` event,
never from the email on `/status`. For the same reason, the seat's
`cachedUsageUtilization.accountUuid` keeps naming the original login.

## Caveats and follow-ups

- **Live proof of the `/usage` write is pending.** I have not run it
  against a real account (by rule). It depends on `claude -p /usage`
  refreshing the seat's `cachedUsageUtilization`, which the census's
  text output and the client's code path suggest it does. If a live
  read does not rewrite the cache, the switch ends `adoption_uncertain`
  exactly as before, so nothing regresses. The issue's live acceptance
  (PR2 Builder, max-e -> max-b) is the proof.
- **The selector diverges on purpose.** `ProfilePool.
  eligible_switch_destinations` (the watchdog's destination selector)
  still uses the Fable family, so it can exclude a destination the
  switch would admit. The selector is stricter, never looser. Moving it
  and the pool onto meters belongs with INFRA-434 S4.
- **The watchdog composition** (`response_watchdog.build_response_watchdog`) does not
  wire the `/usage` read. Its switches still depend on the incumbent's
  own cache refresh (a later `resume` completes them). Only the CLI path
  runs the active read.
- **The `bind` Fable attestation is unchanged.** `bind` still records a
  `fable`/`available` operator attestation on the seat alias. With
  admission no longer reading Fable, that attestation can now stand for
  a destination whose Fable week is exhausted. A real destination Fable
  cap still reaches the seat through the alias-to-account link.
- **Meter freshness.** For admission, a destination reading is not
  required to be recent: an old reading that shows room admits, because
  the issue says to refuse only on exhaustion. For the adoption proof, a
  reading from a past week is ignored (F3).

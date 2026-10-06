# INFRA-586: the account usage census

`hermes-orchestrator usage-census` (module
`src/hermes_orchestrator/usage_census.py`) reports each seat's stored-login account and live session and every
canonical account's usage meters, each with a typed status (INFRA-602). It replaces the operator tool
`operator-tools/usage-census.py`. The `usage-census` job in
`config/jobs.example.yaml` runs it every 15 minutes.

## Defects in the tool it replaces

- A seat was mapped to an account by comparing login e-mails. A seat that
  was mid-switch, or a stale artifact, gave the wrong mapping.
- Running agents were found by scraping `ps -E` for `CLAUDE_CONFIG_DIR=`.
- Every account was probed at once, in a thread pool with one worker per
  account, so it ran several native `claude` processes in parallel.
- Idle accounts ran `claude -p /usage` inside the canonical store. That
  can refresh the canonical credential outside the renewal fence, which
  breaks INFRA-434 invariant I1.
- Inside the idle window it returned the previous idle row as that run's
  data (`idle-probe.json`). Old numbers were presented as fresh.
- It never checked `credential_invocation_fences`.
- It had no typed status per account. `/usage` was scraped from CLI text.
- It wrote no capacity evidence, and its paths were hardcoded.

## What each run does (INFRA-602)

INFRA-602 replaced the three read tiers (the seat cache, the native seat
`/usage` read and the idle scratch probe) with one read path. The census
never runs a native `claude` process. Its only subprocesses are one `ps`
and `security` calls to the Keychain.

1. **Live directories come from the process list.** The
   `live_processes` port (default `process_list_live_claude`) runs
   `ps -E -ww -axo command=` once. It keeps every process whose argv[0]
   basename is `claude` and its `CLAUDE_CONFIG_DIR` exactly as the
   environment spells it: the native client names its Keychain item after
   that string, so `/tmp/x`, `/private/tmp/x`, `/tmp/x/` and a symlink are
   different items. The realpath is used only to compare a live directory
   with a registered one. The output is parsed in memory and never kept.
   When `ps` fails, the port returns `None`: accounts are still read, no
   refresh runs, and the document says `process_list: unavailable`.
2. **Seats are attributed by their stored login.** For each seat in
   `profiles.yaml`/`seats.yaml`, the census reads `oauthAccount.emailAddress`
   from the seat's `.claude.json` (`stored_login_email`). That is the only
   read the census makes inside a seat directory, live or not: no other
   field is kept, and no other file there is opened. The e-mail is matched,
   ignoring case, to the e-mail in each account's canonical `.claude.json`.
   The match gives the seat its account (`attributed`). Otherwise the seat
   gets `no_stored_login`, `unknown_account` or `email_ambiguous`. A live
   directory in neither `profiles.yaml` nor `accounts.yaml` gets its own
   seat row (`seat: live <fingerprint>`, its resolved `config_dir`,
   attribution `unregistered_live_dir`); nothing inside it is read. A
   `/login` in a seat therefore moves the seat on the next run. Nothing in
   the database is consulted for attribution.
3. **A seat's live session** comes from the database (`live_sessions`).
   Each active `project_cells` row gives its `lane_role` and project, and
   each active `worker_bindings` row covers the rest (`reviewer-seat:<p>`
   is role `reviewer`). The process list covers the Coordinator: a seat
   with a running `claude` process and no cell is live, and shows as
   `live (no project cell)`.
4. **Every account is read the same way.** Accounts are taken from
   `config/accounts.yaml` and read one at a time, in configuration order.
   - **An account enrolled with `hermes-orchestrator credential enroll`**
     (INFRA-587) gets one `GET https://api.anthropic.com/api/oauth/usage`
     bearing its own setup token (`OAuthAccountUsageRead.read`,
     `source: oauth_usage`).
   - **Every other account** is read through an access-only copy of its
     canonical store (`CanonicalAccessRead`, `source: canonical_access`).
     The canonical directory's Keychain item (`Claude Code-credentials-<sha8>`)
     is read, and every refresh field (`account_switch._REFRESH_ONLY_FIELDS`)
     is stripped in memory (`access_only`). The copy is never written. When
     the access token is valid for at least `REFRESH_MARGIN` (5 minutes), one
     GET bears it. A usage GET cannot rotate or revoke anything.
   - **Both reads share the same request.** It sends `anthropic-beta:
     oauth-2025-04-20` and a `User-Agent: claude-code/<version>` header. The
     opener never follows a redirect. Nothing is retried within a run, and
     the response is parsed by `oauth_reading`, the dashboard's cache parser.
5. **An expired canonical token is refreshed only when that is proven
   safe.** No refresh runs in any of these cases:
   - the process list is unavailable (`refresh_unproven`,
     `process_list_unavailable`);
   - a parsed live `CLAUDE_CONFIG_DIR` is not an existing directory, for
     example a path with a space that the `ps` parse cut short
     (`refresh_unproven`, `live_config_dir_unresolved`). This blocks every
     refresh in that run, because the cut value could hide a live
     canonical directory;
   - a running `claude` process uses the canonical directory
     (`canonical_store_live`);
   - an active credential invocation fence names the canonical store
     (`fenced_skipped`);
   - the store holds no refresh grant (`token_expired`).

   Otherwise, the sha256 of the canonical refresh grant is compared with
   the grant's digest in every other store that could hold it:
   - every seat's Keychain item, including a seat whose path is another
     spelling of the canonical directory (a symlink): only the canonical
     item itself, the exact same path string, is skipped;
   - every other canonical account's item;
   - the item of each live `CLAUDE_CONFIG_DIR`, under its raw spelling, its
     normalized path and its realpath when those differ from a registered
     path (a seat run through a symlink is labelled `seat <alias> (live
     path)`);
   - the default login.

   An equal digest refuses `grant_shared` and names the holder (for
   example `seat max-c`, an `account-switch` copy). Refreshing would revoke
   that holder. Only `security` exit 44 (errSecItemNotFound) reads as "this
   store holds nothing"; any other failed read refuses `refresh_unproven`
   (`SecurityCommandCredentialStore.read_item`). Neither grant nor digest
   is ever printed, logged or kept.

   `security -i` does not follow POSIX quoting (INFRA-434 S1), so no JSON
   is ever quoted onto its line. The item goes as `-X` hex, a plain word
   whatever it holds; the account must be a plain word and the service is
   the single-quoted `Claude Code-credentials-<sha8>` form the store has
   always sent (`account_switch.security_add_line`). `security -i` reads
   one line into a fixed buffer, so the whole line must be at most
   `SECURITY_STDIN_MAX_LINE` (4000) bytes. Before the POST the census
   checks that the stored item fits with `SECURITY_REFRESH_HEADROOM`
   (1024) bytes to spare, so the refreshed item still fits
   (`SecurityCommandCredentialStore.rewritable`). Otherwise it refuses
   `refresh_unsavable` before the POST.

   Immediately before the POST (correction 6cf4c737) the census checks
   two more things and sends nothing when either fails:
   - **The renewal owner's claim.** INFRA-388's `credential_renewal` is
     the one refresh owner per source store. On its read-only
     connection the census reads that module's journal for the canonical
     grant's aggregate, `credential_grant:canonical:<alias>:<config-dir
     fingerprint>`. The id comes from `credential_renewal._aggregate_id`
     and the reads are its own `_pending_trigger_intent` and
     `_newest_open_claim` queries (`renewal_claim_check`). Two cases
     refuse `refresh_unproven` (`renewal_claim_open`): an unsettled
     `trigger_intended` (whatever its deadline), or an open
     `claimed`/`takeover`/`renewed` whose `expires_at` is still ahead
     (or unparseable). A claim closed by `released` does not refuse
     (`completed` and typed refusals are always journaled together with
     `released`), and neither does a lease that has expired. A failed
     read refuses `refresh_unproven` (`renewal_claim_unreadable`).
   - **The grant itself.** The canonical item is read again. If its
     refresh grant's sha256 is no longer the one read at the start,
     another refresher has rotated it, and the census refuses
     `refresh_unproven` (`canonical_grant_changed`) instead of replaying
     the rotated-away grant.

   Only then does the census make one `grant_type=refresh_token` POST
   (`OAuthTokenRefresh`). It writes the result to the canonical item alone
   through `SecurityCommandCredentialStore.replace_oauth`: it re-reads the
   item and refuses unless the stored refresh grant's sha256 still equals
   the one refreshed (compare-and-set; a failed read there is
   `canonical_grant_unreadable`), re-checks the full line, writes it in
   one `security -i` `add-generic-password -U` call on stdin (so no token
   is ever in argv), keeping the item's other keys, and reads the item
   back: the whole item must equal what was written. Any failure there is
   `refresh_not_saved`. The census uses the new access token only
   after that confirmed write (`refreshed: true`).

**One pass at a time.** `run` holds a non-blocking `fcntl.flock` on
`<out dir>/.census.lock` for the whole pass: config, reads, refresh,
sink and outputs. This is the idiom of
`deploy.lifecycle.install_harness_launcher`. A second pass (the 900 s
job plus a hand run) prints `{"ok": false, "reason": "census_running"}`
and exits 1. It builds no ports, reads no store, the process list or
the database, and writes nothing. A plain rerun after the running pass
ends clears it. The lock goes with its handle, so a crashed pass
never leaves it held.

Reads run strictly one at a time under one global `--budget` (default
600 s), checked before each account. One read is bounded by
`--read-timeout` (default 15 s), or twice that for a refresh followed by
a GET, and never by more than the remaining budget.

## Statuses (`CensusStatus`)

Every status except `ok` and `no_meters` carries `fix`, the one command
that clears it. That command is either `hermes-orchestrator credential
enroll --account <alias>` (an enrolled account is read with its own
setup token, never through its canonical store) or `hermes-orchestrator
usage-census` (rerun).

Some `refresh_unproven` details describe this run, not the canonical
store, so enrolling does not clear them. Each has its own fix
(`_FIX_BY_UNPROVEN_DETAIL`):

| detail | fix |
| --- | --- |
| `process_list_unavailable` | `hermes-orchestrator usage-census` |
| `live_config_dir_unresolved` | stop the `claude` process whose `CLAUDE_CONFIG_DIR` is live directory `<fingerprint>` (the realpath fingerprint, also that directory's `live <fingerprint>` seat row), then rerun `hermes-orchestrator usage-census` |
| `renewal_claim_open`, `renewal_claim_unreadable` | `hermes-orchestrator usage-census` (after the renewal settles) |
| `canonical_grant_changed` | `hermes-orchestrator usage-census` |

An unreadable peer store (`<peer> unreadable`) keeps the enroll fix.

| status | meaning | fix |
| --- | --- | --- |
| `ok` | A reading fetched this run. | |
| `no_meters` | The reading parsed but carries no meter (a plan without meters). No capacity row. | |
| `budget_exhausted` | The global budget ran out before this account's read. | rerun |
| `fenced_skipped` | The canonical token is expired and an active invocation fence names the canonical store. | rerun |
| `oauth_unauthorized` | The usage GET got HTTP 401/403. | enroll |
| `oauth_rate_limited` | HTTP 429 from the usage GET or the token endpoint. Not retried within the run. | rerun |
| `oauth_read_failed` | Another HTTP status (redirects are never followed), a transport or protocol failure (`transport_<Type>`) or a malformed body. | rerun |
| `oauth_read_timeout` | The usage GET timed out, or no time was left for it. | rerun |
| `credential_unavailable` | The canonical store (or the enrolled token) could not be read, or holds no access token. | enroll |
| `token_expired` | The canonical token is expired and the store holds no refresh grant. | enroll |
| `grant_shared` | The canonical token is expired and another store holds the same refresh grant; the detail names it. Nothing is refreshed. | enroll |
| `refresh_unproven` | The canonical token is expired and the refresh cannot be proven safe: the process list or a store that could hold the grant could not be read, a live directory did not resolve, a renewal claim holds the grant, or the grant changed before the request. Nothing is refreshed. | enroll, or the detail's own fix (above) |
| `canonical_store_live` | The canonical token is expired and a running `claude` process uses the canonical directory. Nothing is refreshed. | enroll |
| `refresh_unsavable` | The canonical token is expired and its Keychain item is too large for one `security -i` line (with room for the refresh), so it could not be rewritten verbatim. Refused before the POST; nothing is refreshed. | enroll |
| `grant_revoked` | The token endpoint refused the grant (400/401/403). The store is unchanged. | enroll |
| `refresh_failed` | The refresh timed out, failed in transport or got another non-2xx status. The store is unchanged. | rerun |
| `refresh_not_saved` | The token endpoint answered 2xx, so the grant has probably rotated, but the new login was not saved: an unusable body (`malformed_body`), a stored grant that changed since it was read (`canonical_grant_changed`) or could not be read again (`canonical_grant_unreadable`), a refreshed payload `security -i` cannot carry (`refreshed_item_not_stdin_safe`), or a write that failed or did not read back (`canonical_store_write_unconfirmed`, `canonical_store_write_failed`). The new token is never used, and the store may still hold the rotated-away grant. | enroll |
| `read_error` | This account's read raised something no port classified. The detail is the exception's type name only. The pass continues. | rerun |

INFRA-602 removed `seat_in_use_not_enrolled` (a busy seat no longer
stops an account from being read), and with the old tiers `cache_stale`,
`seat_read_timeout`, `seat_read_failed`, `logged_out`,
`token_expiring_soon`, `no_seat_not_probed`, `idle_skipped` and
`idle_probe_failed`. The `--max-age`, `--idle-every` and
`--no-idle-probe` flags are gone.

Only `ok` rows carry numbers. A previous row is never replayed: only its
`last_ok_at` carries forward.

## Outputs

These go to `--out-dir` (default `<state-dir>/usage`).

- `latest.json` and `history.jsonl` hold one document: `at`,
  `process_list` (`ok`/`unavailable`), `seats`, `accounts`, `warnings`
  and `capacity_rows: {written, refused, preserved, unchanged}`.
- **Each seat row** holds `seat`, `email` (the stored login), `account`,
  `attribution`, `live`, `process_live`, `sessions` (`[{session, project,
  role}]`), `usage_status`, `fetched_at` and `fresh`. When not fresh, it
  also holds `reason` and `fix`. A seat is fresh when its account is `ok`
  and the reading is under 15 minutes old (`FRESH_WITHIN`). Every seat,
  live seats included, is therefore either fresh or names a reason and
  the one fixing command. An unattributed seat's fix is to run `/login`
  in that seat with an account listed in `accounts.yaml`. An
  `unregistered_live_dir` row also holds `config_dir`, and its fix is to
  add that directory as a seat in `profiles.yaml`.
- **Each account row** holds `alias`, `email`, `tier`, `status`,
  `status_detail`, `fix`, `session` / `session_resets`, `week_all` /
  `week_all_resets`, `week_fable` / `week_fable_resets`, `fetched_at`,
  `source`, `refreshed`, `last_ok_at` and `seats`. `email` and `tier`
  come from the canonical `.claude.json`; while a running `claude`
  process uses the canonical directory only `email` is taken and `tier`
  is `null`.
- **A warning** is emitted for every account at or above 90%
  (`WARN_PERCENT`) of its weekly meter or its Fable weekly meter while
  one of its seats is live.
- `latest.md` renders the warnings, a seat table and an account table.
- `latest.json` and `latest.md` are each written to a temp file in the
  same directory, fsynced and `os.replace`d, so a crash mid-write leaves
  the previous file intact. `history.jsonl` is appended.
- The exit code is 0 whenever the census ran. A missing state database
  exits 1 with `state_db_missing` and writes nothing. An unusable
  `accounts.yaml` or `profiles.yaml` exits 1 with `census_config_unusable`
  and writes nothing.

## Capacity rows (`CapacityObservationSink`)

Rows are written only for `ok` accounts, one set per seat whose stored login is the
account, with `profile_alias` set to the seat alias. There are two
dimensions:

- `fable:session` (`limit_kind='session'`), from the five-hour meter;
- `fable`, from the larger of the seven-day and weekly Fable meters.

Every percentage is clamped to 0..100, so a cache
value of 150 reads as 100 (capped), never as unknown. A row is `capped`
when the meter is at 100 or more with a future reset. Otherwise it is
`available`, with no `resets_at`. `source` is `usage_census`.

An account no seat is logged into produces no rows.

`account_alias` and `used_percent` are written to the migration-0139
columns by `usage_census._insert_capacity_row`, the one census writer,
as attribution. Nothing reads them yet (reviewer decision 14): the
reader-side fields are left to the issue that reads them.

**A replayed reading adds no row** (reviewer decision 13). Before each
insert the sink reads that slot's newest census row
(`_repeats_newest_census_row`); when it has the same `observed_at` and
`state`, the row is not written (counted in `capacity_rows.unchanged`).
A changed state adds one row.

The default sink writes every row of a run in one `BEGIN IMMEDIATE`. A
schema refusal, or a database still locked after the busy timeout,
rolls back the whole run and is reported in `capacity_rows.refused`
(`capacity_schema_refused: ...` / `capacity_db_unavailable: <Type>`);
the output files are still written.

**A census row never weakens an authoritative cap.** The capacity
reader is newest-row-wins per `(profile_alias, model)`
(`ProfileCapacityEvidence.latest`), so any census row written after a
provider, watchdog, switch or operator row would supersede it. Inside
the same `BEGIN IMMEDIATE`, before each insert, the sink reads that
slot's newest NON-census row (`_weakens_authoritative_cap`), never an
earlier census row that may itself sit on top of a live cap. The census
row is not written (counted in `capacity_rows.preserved`) when that row:

- was observed after the census reading was fetched, whatever its
  state (an operator attestation of `available` included); or
- is a `monthly_spend` cap, or a cap with no `resets_at` (only a newer
  authoritative observation clears those; the census never does); or
- is a cap whose `resets_at` is still ahead.

The one exception is a census `capped` row whose `resets_at` reaches at
least as far as a timed cap's: that strengthens the cap and is written.
A cap whose reset has passed and that predates the reading is cleared
by the census reading as usual.

## Contract notes (review contract sections 1 and 2)

The entry point for every operation is the `usage-census` CLI subcommand
(`cli.main`), which the `usage-census` scheduled job runs. Tests drive
`cli.main` with fake ports (a file-backed Keychain, tmp seat and
canonical directories, a fake process list, a fake opener).

**Seat attribution and live sessions.**
- *State change:* none. The census reads each seat's `.claude.json`
  e-mail and the database `mode=ro`.
- *Identity check:* the stored e-mail must equal exactly one canonical
  login's e-mail.
- *Competing mutation:* a `/login` during the run is seen on the next
  run. Each run reads the e-mail once and never caches it.
- *Refusal:* an unattributable seat carries a typed reason and the
  `/login` fix.

**Access-only read.**
- *State change:* none. The census reads the Keychain item and makes one
  GET.
- *Replay:* each run fetches afresh and never replays numbers
  (`test_a_second_run_never_replays...`).
- *Refusal:* a typed status, with zero writes to any store.

**Proven-safe refresh.**
- *State change:* one replace of the canonical Keychain item. This is the
  census's only credential write.
- *Identity check:* the sha256 of the grant is compared with every peer
  store before the POST. Any unreadable peer, a live canonical
  directory, an unavailable process list or a fence refuses first.
  Immediately before the POST the renewal journal is read for the
  grant's `credential_grant:canonical:<alias>:<fingerprint>` aggregate,
  and the canonical grant is read again and compared with the digest
  that was proven. An open claim, an unsettled intent or a changed digest
  refuses with zero writes and no request.
- *Replay:* the next run sees a valid token and makes no POST.
- *Interrupted refresh:*
  - A failed POST leaves the store unchanged (`grant_revoked`,
    `refresh_failed`, `oauth_rate_limited`).
  - A failed write leaves the previous item, because `add-generic-password
    -U` is one call. A write is trusted only after a read-back shows the
    whole item exactly as written. Otherwise the census reports
    `refresh_not_saved` and never uses the new token.
  - A crash between the POST and the write can leave the store holding a
    grant the server has already rotated away. The next run then reports
    `grant_revoked`, and the fix is to enrol the account.
- *Competing mutation:*
  - Another census pass is refused `census_running` by the lock
    (`test_a_second_census_is_refused_while_one_runs`).
  - A concurrent refresher (the renewal owner, a `/login`, an
    `account-switch` restore) that rotates the grant before the
    pre-request read is refused `refresh_unproven`
    (`canonical_grant_changed`), and nothing is sent
    (`test_a_grant_rotated_before_the_request_is_never_sent`).
  - A renewal claim or an unsettled intent refuses `renewal_claim_open`
    (`test_an_open_renewal_claim_blocks_the_refresh`). A released,
    completed or expired claim does not
    (`test_a_closed_renewal_claim_does_not_block_the_refresh`).
  - One residual window remains, between the pre-request read and the
    POST. A writer that replaces the item there is still caught by the
    compare-and-set in `replace_oauth` (`refresh_not_saved`,
    `canonical_grant_changed`), but the POST has already been sent.
    The renewal owner writes its own fence before its trigger, and the
    census does not write to that journal, so the two are not
    serialized inside one transaction.
  - The census has no lock against an `account-switch` that COPIES the
    canonical grant into a seat in the window. That leaves the canonical
    item unchanged, and the rotation then revokes the copy.

**Capacity rows.** One `BEGIN IMMEDIATE` per run, as described in
"Capacity rows" above.
- *Replay:* a replayed reading adds no row.
- *Competing mutation:* newest-row-wins, and an authoritative cap is
  never superseded.

**Outputs.**
- *State change:* `latest.json` and `latest.md` are replaced atomically,
  and `history.jsonl` is appended.
- *Crash:* a crash before the replace leaves the previous outputs.
- *Refusal:* a missing state database or an unresolved config root
  writes nothing. A config failure writes no output. The lock file
  `<out dir>/.census.lock` is created before the config is read, so it
  may exist. `census_running` writes nothing.

## Section 5 search (existing mechanisms)

| Searched | Found | Used |
| --- | --- | --- |
| Command shape | `token_census.py` (`build_parser`, `run`, `mode=ro` DB) | Copied its shape and CLI wiring. |
| Usage body parse | `dashboard_sources.usage_windows_from_cache` | Reused via `oauth_reading`. |
| OAuth usage GET | INFRA-586 `OAuthAccountUsageRead` | Extended with `read_with_token` for the access-only copy. |
| Access-only copy | `account_switch._REFRESH_ONLY_FIELDS` (the off-store probe's mirror) | Reused for the in-memory copy. There is no scratch directory, because no native process runs. |
| Keychain boundary | `account_switch.SecurityCommandCredentialStore` | Extended with two public methods, `read_item` (only exit 44 is absence, as `keychain.Keychain.read_classified` and `_delete_async` already treat it) and `replace_oauth` (compare-and-set, the item as `-X` hex on a bounded line, whole-item read-back) and `rewritable`, and an injectable `runner`. The census no longer touches its private members. The write goes through `security -i` on stdin. |
| Token expiry | `account_switch._expires_at_datetime`, `CANONICAL_PROBE_MINIMUM_VALIDITY` | Reused. |
| Fence check | `account_switch.invocation_fence_active` | Reused. |
| Refresh owner per source store | INFRA-388 `credential_renewal` (claim/takeover/renewed/released journal, trigger intents) | Read, never written: its `_aggregate_id`, `_newest_open_claim` and `_pending_trigger_intent` on the census's read-only connection (`renewal_claim_check`). |
| One pass at a time | `deploy.lifecycle.install_harness_launcher` non-blocking `fcntl.flock` | Same idiom on `<out dir>/.census.lock`. |
| Read-only database | `cli._ReadOnlyDashboardDatabase` over one `mode=ro` connection | Reused. |
| Live sessions | `dashboard_sources._ACTIVE_CELL_STATES`, `project_cells.lane_role`, `worker_bindings` | Reused. |
| Atomic write | `native_supervisor` temp file + `os.replace` pattern | Same pattern (`_write_text_atomic`). |
| Capacity insert | `cells.record_provider_limit_observation` and others | Unchanged from INFRA-586: `_insert_capacity_row`. |

## Caveats

- **Unverified live:** the token endpoint
  (`https://console.anthropic.com/v1/oauth/token`), its JSON body and the
  client id are what the native client uses, but no test has exercised
  them against the real service. The OAuth usage body shape is likewise
  SUSPECTED to match the cache's `utilization` object.
- **Refresh-token rotation:** a crash between the POST and the store
  write loses the rotated grant (see the contract notes above).
- **Process-list parsing:** a `CLAUDE_CONFIG_DIR` containing whitespace is
  not parsed correctly. It then fails to count as live, which only
  matters for the refresh gate.
- **Peer reads:** the peer comparison reads the Keychain items of live
  seats, never their directories, and only when a refresh is otherwise
  due.
- **Preserved items are not compared:** `Claude Code-credentials-preserved-<account key>`
  items (an `account-switch` preservation) are keyed by an account
  fingerprint from the switch journal, which the census does not read, so
  a preserved copy of a canonical grant is not detected.
- **A 400 from the token endpoint** reads as `grant_revoked`, including
  one caused by a wrong endpoint or client id. That is safe (nothing is
  written, and the fix is to enrol) but may name the wrong cause.
- **A canonical item too large for one `security -i` line** (about
  1.4 KB of JSON once hex-encoded with headroom; many `mcpOAuth` entries)
  refuses `refresh_unsavable`. The 4096-byte line buffer the bound is set
  under was not measured against the real `security` binary.
- **The Coordinator's role:** it is not recorded in the database, so it
  shows as `live (no project cell)`.
- **Capacity rows:** every run fetches fresh readings, so `observed_at`
  changes on every run and capacity rows are written on every run.
- **Migration 0139, an authoritative-cap preservation rule and the
  timeout note:** these are unchanged from INFRA-586 (see git history).

## Cutover

The live host still runs the operator tool through the entry
`jobs migrate-launchd` wrote from the retired plist. To move it to this
command (operator steps; nothing here edits live configuration):

1. In the live config root's `config/jobs.yaml`, replace the
   `usage-census` entry's `command` with the launcher form in
   `config/jobs.example.yaml`. Keep `interval_seconds: 900` and
   `timeout_seconds: 840`.
2. Retire `operator-tools/usage-census.py` from the live config root and
   delete `<state dir>/jobs/launchd-retired/com.<operator>.usage-census.plist`.
3. Verify only one writer remains:
   - `launchctl print gui/$(id -u)/com.<operator>.usage-census` reports no
     such service;
   - `<state dir>/usage/latest.json` has `seats` and `process_list` after
     the next interval.

## Follow-ups

- Reviewer decision 14: reading `account_alias`/`used_percent` back is
  deferred to the issue that reads them.

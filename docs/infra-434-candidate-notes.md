# INFRA-434 S1 candidate notes: probe hygiene and guard coverage

Slice S1 of `docs/infra-434-diagnosis.md` section 4. S2-S4 are not started.
The census replacement named in S1.1 belongs to S4 and is not here.

## What changed

| Item | Change |
|---|---|
| S1.1 (I1) | No native identity turn runs in a store the registry classifies as canonical. `_probe_verified` routes every canonical probe to `AccountSwitch._probe_canonical_off_store`, which runs INFRA-433's access-only scratch copy (`_prove_by_forced_refetch`) as the only turn. This covers `verify-account`, the `begin` destination probe, and the adoption and `refresh_mirror` write-step re-probes, because all of them go through `_probe_verified`. |
| S1.2 | The unawaited `delete_preserved` (diagnosis CR:1566) was already fixed on main by INFRA-433 (13f02a6f): `_discard_snapshot_dir` goes through `discard_harness_scratch`, which awaits each delete. S1 adds the regression test the fix lacked. The renewal doubles are sync, so they could never show the bug. |
| S1.3 (I2) | `tests/test_credential_write_sites.py` lists every `write_access_only` and `restore_preserved` call site in the package, pins each one to its guard, and fails on any new site. Renewal now refuses a grant whose snapshot root is canonical, before its claim. Seed writes were already refused through `SeatStoreLayout`'s overlap and `is_private` checks; they now have a test through the production loader. |
| S1.4 (I3) | `Keychain.create` passes the secret to `security -i` on stdin. It no longer passes it on argv. `security -i` splits its line with its own rules, not POSIX quoting: adjacent quoted pieces don't join, and a backslash inside single quotes is an escape, so `"p\q"` would be stored as `pq`. So no quoting is trusted: the secret, service and account must each be a bare word in `[A-Za-z0-9._~-]`, joined with spaces, or the call is refused before anything runs. |

## Review contract (docs/review-contract.md), per changed operation

### A. Canonical identity probe

- **Entry points:**
  - `python -m hermes_orchestrator.account_switch verify-account --kind canonical --alias A` (`AccountSwitch.verify_alias`);
  - `account-switch begin` / `AccountSwitch.execute`, via the destination probe;
  - `_read_destination_for_write` (adoption and `refresh_mirror`).
- **State change:**
  - Nothing in a canonical store.
  - One Harness-owned scratch dir, `<state>/account_switch/identity-refetch/identity-refetch-*`, gets the canonical `.claude.json` with `profileFetchedAt` stripped, plus an access-only keychain item. Both are deleted in `finally`, and the directory only after the item's delete is confirmed.
  - There are no journal rows of its own. The caller writes its binding or switch rows exactly as before.
- **Identity checks:**
  - The canonical artifact's `accountUuid` is read passively.
  - The scratch turn's re-fetched `accountUuid` must equal it (`ProfileFetchedAtEvidence` on the scratch snapshots).
  - The passive `auth status` read follows, with its `configDirectory` and `grant_revoked` checks unchanged.
  - `verify_alias` still re-reads the store and artifact inside its commit.
- **Retry and recovery:**
  - Rerunning `verify-account` is the replay. It is a zero-write `already_bound` with a fresh scratch proof.
  - A scratch copy left by a crash is swept by the next proof (`_sweep_refetch_leftovers`, INFRA-433).
  - Competing logins are caught by the existing post-probe re-read CAS. The tests are unchanged and pass.
- **Refusals (zero events, zero writes to canonical or seat stores):**
  - `token_expiring_soon`: the canonical access token expires within `CANONICAL_PROBE_MINIMUM_VALIDITY` (5 min), or already has. The check runs first, before any native command: no turn and no passive read, on the `require=False` seat-probe path as well (critique 2). The clearing step is a native refresh: renewal of a bound seat, or one operator-attended `claude` session under that directory. The refusal names the directory's fingerprint, never its path.
  - `grant_revoked`: the scratch turn reports the unexpired access token not logged in while the store holds a complete credential. This is the same reason the in-place turn gave.
  - `account_identity_unverified`: the scratch turn failed, did not re-fetch, or re-fetched a different account.
  - `account_identity_unavailable`: the canonical artifact names no account.
- **Tests (through the entry points):**
  - `test_verify_account_never_runs_a_native_turn_in_a_canonical_store`: CLI; normal success plus replay.
  - `test_an_expiring_canonical_token_refuses_before_any_probe`: CLI refusal, parametrized over expiring soon and already expired.
  - `test_a_switch_onto_a_canonical_destination_never_turns_in_its_store`: full `execute`.
  - `test_the_seat_probe_of_a_canonical_dir_checks_expiry_before_any_native_read`: `_probe_seat` (`require=False`); fails on the pre-critique ordering (checked).
  - `test_bind_names_working_clearing_steps_for_an_expiring_canonical_mirror`: `bind`'s 2h refusal on a canonical destination names one native `claude` session plus `refresh-mirror`/`resume`, or `abandon`, instead of "call refresh_mirror" (critique 3). `abandon` is then run and clears the switch. A seat destination still names `refresh-mirror`.
  - The INFRA-433 forced re-fetch tests were updated to the new shape. The canonical turn now always runs in the scratch copy.
- **Behaviour change:**
  - A canonical dir whose `.claude.json` names account B while its credential is account A's, with a stamp older than 24h, was re-fetched in place before S1 and bound A. It now refuses `account_identity_unverified` and names the clearing login. The Harness no longer lets a native turn rewrite a canonical artifact (`test_a_mismatched_canonical_past_the_client_window_is_refused_off_the_store`).
- **Cases skipped:**
  - Interrupted external action: there is no durable write before the turn.
  - Follow-on transition: the binding and switch lifecycles are unchanged.

### B. Renewal snapshot guard (`CredentialRenewal.tick` -> `_renew_grant`)

- **Entry point:** `CredentialRenewal.tick`, the maintenance step and the `credential-renewal` CLI.
- **State change:**
  - The refusal writes none.
  - The normal path is unchanged.
- **Check:**
  - `accounts.kind_of(snapshot_root) == "canonical"`, evaluated before the claim.
  - This is the same predicate and outcome constant that `_refresh_seat` already uses.
- **Refusal:**
  - Outcome `canonical_store_protected`, cause `snapshot_root_in_canonical_store`, for the grant and for each seat.
  - Zero events, zero store calls, and the trigger is never invoked.
  - To clear it, move the state directory out of every `accounts.yaml` directory.
- **Tests:**
  - `test_a_snapshot_root_inside_a_canonical_store_refuses_with_zero_writes`, parametrized over the root equal to the canonical dir and nested in it.
  - It fails with the guard removed (checked).
- **Cases skipped:** replay, competing mutation and interruption are unreachable because the refusal happens before the claim.

### C. Seat seed (no production change)

- **Entry point:** `load_launch_profiles` then `build_seat_store_seed(...).seed`.
- **Test:** `test_the_seed_refuses_every_path_the_registry_classifies_canonical`. It covers:
  - `seat_root` equal to a canonical dir;
  - `seat_root` inside a canonical dir;
  - `seat_root` containing the canonical dirs;
  - a usable layout handed an explicit canonical `config_dir`.

  Every case refuses typed with zero store writes, zero events and byte-identical canonical dirs.

### D. Snapshot vault delete (S1.2)

- **Entry point:** `CredentialRenewal.tick`.
- **Test:** `test_an_async_stores_snapshot_vault_items_are_deleted_on_settlement`.
  - The store's `delete_preserved` and `delete_scratch` are `async def`, as in production, and record only when awaited.
  - `RuntimeWarning` is turned into an error.
  - The vault must end up empty, and the source must be the only holder of its refresh grant.

### E. `Keychain.create`

- **Entry points:**
  - `RemoteCredentialService.initialize`, which creates the remote console's signing secret and token;
  - `Keychain.create` itself.
- **State change:** one `security -i` process with `add-generic-password -s S -a A -w <secret>` on stdin, as bare words joined with spaces (no quoting). The existence probe before it and the no-`-U` fail-closed rule are unchanged. `security -i` exits 1 when the command fails (verified live by the coordinator with a harmless command), so the exit-status check holds.
- **Refusal:**
  - `KeychainWriteError` is raised before any process runs for a secret, service or account outside `[A-Za-z0-9._~-]`: a quote, backslash, space, tab, line break, NUL, or an empty string. The current callers (`remote/auth.py`) generate secrets with `secrets.token_urlsafe(32)`, which always passes.
  - `KeychainItemExists` is raised as before.
  - Neither message carries the secret.
- **Tests (`tests/remote/test_auth.py`):**
  - `test_keychain_create_never_puts_the_secret_on_argv`;
  - `test_remote_initialize_writes_both_secrets_over_stdin_only`;
  - `test_keychain_create_refuses_a_non_bare_secret_before_running_anything`;
  - `test_keychain_create_refuses_a_non_bare_service_or_account`;
  - the existing create tests, updated to read stdin with a plain whitespace split. A POSIX `shlex` parse would hide the quoting bug.

## Existing mechanisms reused (review contract section 5 search)

- **Scratch copy:** reuses INFRA-433's `_prove_by_forced_refetch`, `is_harness_scratch_dir` and `discard_harness_scratch`. No new scratch mechanism.
- **Expiry refusal:** reuses the existing `token_expiring_soon` reason (`bind`'s mirror validity check) and `_expires_at_datetime`. I searched for `expir` and `token_expiring_soon` in `account_switch.py` and `credential_renewal.py` and found no other probe-expiry refusal.
- **Snapshot guard:** reuses `CANONICAL_STORE_PROTECTED` and the `kind_of(...) == "canonical"` shape from `CredentialRenewal._refresh_seat`.
- **stdin write:** reuses the `security -i` shape of `SecurityCommandCredentialStore._write`, but not its `shlex.join` quoting.

## Caveats

- **The passive `auth status` read still runs under the canonical directory.** It was live-verified as passive on 2026-09-19: it does not rewrite the artifact. It is not proven never to refresh an expired token. The new expiry pre-check keeps it from running on an expired canonical token.
- **An idle canonical account's access token is no longer refreshed as a side effect of `verify-account` or `begin`.**
  - Once its token is within 5 minutes of expiry, both refuse `token_expiring_soon` until the token is refreshed natively.
  - `bind` still requires 2h of mirror validity. A switch onto a canonical account whose token has less than 2h left can reach `token_expiring_soon` at `bind`, and `refresh_mirror` can no longer refresh the canonical token by probing it.
  - Renewal renews canonical sources only for bound seats. S3/S4 (the fan-out and meters) are where idle-account freshness belongs.
- **I1 is not fully closed live until S4.** The operator tool `usage-census.py` still runs `claude -p /usage` in every canonical directory every 15 minutes (the launchd census job). That is a native turn in a canonical store, outside renewal's fence. S1 closes every probe the Harness itself starts. The census is replaced by S4's scratch-copy probe, and its plist is deleted in the same candidate.
- **Not in this slice (a finding for S3):** `SecurityCommandCredentialStore._write`/`_write_async` also pass `shlex.join` output to `security -i`. Its payload is the credential JSON. `shlex.join` wraps that in one single-quoted word, which `security -i` reads intact only while the JSON holds no `'` or `\`. That holds for today's OAuth token values, but nothing enforces it. It is proven live only by `keychain-probe.py`'s shape. No real Keychain was touched here.
- **Operator step, unchanged from the diagnosis:** after this lands, `verify-account --kind canonical` per account still runs one native turn per account, now on a scratch copy.

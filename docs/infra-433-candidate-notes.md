# INFRA-433 candidate notes

Diagnosis: `docs/infra-433-diagnosis.md`.

## Summary

The probe result is parsed correctly. On every installed client
(2.1.277, 2.1.278, 2.1.280), the native client re-fetches the server
profile only when `oauthAccount.profileFetchedAt` is missing or at least
24 hours old. `/login` stamps the profile when it logs in. So after a fresh
login the minimal turn leaves the stamp alone, and `ProfileFetchedAtEvidence`
refuses it as "predates this operation's probe".

The first candidate (9d63a29a) trusted the unchanged fresh stamp. The
security critique showed that this binds the account `.claude.json`
names, not the account the credential belongs to (B1). This candidate
forces the re-fetch in a Harness-owned scratch copy instead.

## Change

`src/hermes_orchestrator/account_switch.py`:

- The 9d63a29a relaxation is removed: `NATIVE_PROFILE_TTL`,
  `NATIVE_PROFILE_TTL_VERIFIED_CLIENTS` and `trust_fresh_profile`.
  `IdentityEvidencePort` and `ProfileFetchedAtEvidence` are unchanged
  from main.
- `_probe_verified` checks whether the turn completed but left
  `oauthAccount` unchanged (`_profile_not_refetched`). This applies to
  every store kind. In that case `_prove_by_forced_refetch` runs:
  - It creates a scratch directory
    `<state_dir>/account_switch/identity-refetch/identity-refetch-<random>`.
  - The directory gets the artifact without `profileFetchedAt` and an
    access-only mirror of the post-turn credential
    (`write_access_only`). There is no refresh token, so nothing can
    rotate.
  - One turn runs there. The causal rule must hold on the scratch copy,
    and the re-fetched `accountUuid` must equal the artifact's.
  - A `finally` block deletes the scratch keychain item and then the
    directory (`discard_harness_scratch`). The keychain item is deleted
    only when this call wrote it, and a pre-existing item is never
    written or deleted. The directory is removed only after the delete
    is confirmed (exit 0, or 44 for "not found"). A leftover directory
    therefore always marks a leftover item. A `BaseException` (a second
    cancel, Ctrl-C) raised during the delete is caught: the delete is
    retried once, the directory step still runs, and then the exception
    is re-raised.
  - Before writing, it asserts that the scratch is neither a canonical
    nor a seat store (`_store_kind(scratch) is None`). The scratch write
    is the one write that does not pass `_assert_writable_seat_store`,
    and that docstring now names this exception.
  - Errors from the pre-check read and from the copy become typed
    `account_identity_unverified` refusals. They show the config-dir
    fingerprint, never a path.
  - **Clearing command for a leftover scratch copy: rerun
    `python -m hermes_orchestrator.account_switch verify-account --kind
    <kind> --alias <alias>`.** Every proof first sweeps the
    `identity-refetch-*` directories that are older than the
    verification budget (`adoption_poll_deadline_seconds`, 180 s). For
    each one it deletes the keychain item, then the directory once that
    delete is confirmed. This covers a SIGKILL, a double cancel and a
    failed keychain delete.
- `LoginArtifactCopier` and `FilesystemLoginArtifactCopier` move from
  `credential_renewal.py` into `account_switch.py`. The copy drops
  `oauthAccount.profileFetchedAt`, is written owner-only, and never
  touches the source.
- `CredentialStorePort.delete_scratch(config_dir)` is new. The production
  store deletes the live item only for a directory that passes
  `is_harness_scratch_dir`, and raises for any other directory. That
  means an absolute `.../identity-refetch/identity-refetch-*` path or an
  absolute `.../credential_renewal/snapshots/<intent>` path. It confirms
  the delete: exit 0 or 44 counts as done, and any other exit raises.
  `_delete_async` (which `delete_preserved` also uses) now checks the
  exit status instead of ignoring it.
- Scratch and snapshot directories are created with mode 0700.
- `verify_alias` reads `claude --version` once (under the scrubbed
  identity environment) and journals `client_version` (`X.Y.Z` or `None`)
  on `account_alias.bound`.
- Refusals name the config-dir fingerprint, not the path. They say "log
  in again" only where logging in again clears the refusal.

`src/hermes_orchestrator/credential_renewal.py`: it uses the shared
copier, so the renewal snapshot has no stamp and `_prove_turn`'s causal
rule holds at any stamp age (I1).

It also fixes a pre-existing INFRA-388 violation on main.
`_discard_snapshot` now deletes the snapshot directory's OWN live
keychain item (`delete_scratch`) before it removes the directory. That
item is `restore_preserved`'s copy of the source's complete credential.
After a landed trigger it holds the current, rotated refresh grant. It
used to be left behind, a live second holder of a refresh grant, which
broke the one-holder-per-refresh-grant rule. This change closes that
violation. A live snapshot, a predecessor's snapshot and the orphan
sweep all go through one async cleanup (`_discard_snapshot_dir`). It
confirms both vault deletes and the item delete before it removes the
directory. A failed delete leaves the directory, and the next tick's
orphan sweep clears it. The old synchronous path called the async
production `delete_preserved` without awaiting it, so on that path the
vault entry was never deleted either. That is fixed too.

`tests/conftest.py`: autouse fixtures keep every test from spawning the
real `claude --version`. They also refuse the real `claude` or
`security` at `subprocess.run`/`Popen` (which asyncio's transport also
uses), `asyncio.create_subprocess_exec` and every `os.exec*`. "Real"
means a bare name found on `PATH`, or any path outside the temp
directory. A fake `claude` that a test writes under `tmp_path` still
runs.

## Tests

`tests/test_account_switch.py`, new:

- `test_a_credential_under_another_accounts_artifact_never_binds_that_account`
  (1 min, 23h59m). Account A's credential is stored under an artifact
  naming B. The result is a refusal: nothing is bound, the canonical is
  untouched, the scratch copy got an access-only mirror and is gone
  afterwards. **This test fails at 9d63a29a** ("DID NOT RAISE": B was
  bound) and passes now.
- `test_a_mismatched_canonical_past_the_client_window_binds_the_true_account`
  (25h). The canonical turn re-fetches in place, and the native client
  rewrites the artifact to A. It binds A, never B. See decision 1.
- `test_verify_account_binds_a_fresh_canonical_login_through_a_forced_refetch`
  (6 cases: 1 min, 23h59m, 25h, in two result shapes). A matching fresh
  login binds through the scratch copy, and the 25-hour case binds in
  place with no scratch copy.
- `test_a_fresh_seat_login_verifies_through_the_same_forced_refetch`.
  A fresh seat binds. The same seat holding B's mirror under S's
  artifact is refused.
- `test_every_forced_refetch_failure_refuses_and_leaves_no_scratch`
  (not logged in, turn error, timeout, a client that does not re-fetch).
- `test_a_failed_scratch_mirror_write_still_deletes_the_scratch_item`
- `test_an_occupied_scratch_keychain_item_is_never_written_or_deleted`
- `test_a_fresh_canonical_login_still_refuses_a_genuine_turn_failure`
  (3 cases, no scratch copy made).
- `test_the_binding_event_records_the_client_version_read_once`

`tests/test_credential_renewal.py`, new:

- `test_a_source_logged_in_inside_the_client_window_still_proves_its_renewal`:
  a gated fake client with a source logged in 1 hour ago. It fails with a
  verbatim copy (`source_identity_unverified`) and completes with the
  stamp stripped.
- `test_the_login_artifact_copy_strips_only_the_profile_stamp`: the real
  filesystem copier.

Updated (M1). Each pins its branch with `match=`:

- `test_verify_account_binds_only_an_artifact_its_own_probe_refreshed`:
  the same-second, future-dated and 1-hour unchanged stamps (the original
  cases on main) are restored. They refuse on the forced re-fetch branch
  ("was not re-fetched either"). The rewritten-future case pins
  "future-dated". A new rewritten-stale case pins the strict "predates"
  branch at integration level.
- `test_switch_refuses_a_destination_artifact_the_probe_did_not_advance`:
  the same-second stamp is restored and pinned to the forced re-fetch
  branch.
- `test_causal_evidence_comes_from_the_turn_never_from_auth_status`:
  runs at 1 min, 1 hour and 25 hours. A passive-only turn port never
  binds, at any age. The forced re-fetch's turn is the same port, and it
  touches nothing. At 9d63a29a this was true only for stale stamps.
- `test_stale_profile_fetched_at_refuses_account_identity_unverified`:
  pins the branch, and allows only the scratch write.

## Security critique (9d63a29a) disposition

| Finding | Disposition |
|---|---|
| B1 Blocker: binds the account the artifact names, not the credential's | Fixed. The relaxation and `NATIVE_PROFILE_TTL` are removed, and a forced re-fetch runs in a Harness-owned scratch copy (stamp stripped, access-only mirror, deleted in `finally`) for every store kind. The A/B test fails at 9d63a29a and passes here. |
| I1 Important: renewal refuses a fresh source's renewals after a paid rotation | Folded in. Renewal composes the shared copier, which strips `profileFetchedAt`. Tested with a gated fake client (fails with a verbatim copy). |
| I2 Important: "Harness never writes a canonical store" is false | Corrected in the diagnosis ("Who writes a canonical store"), in `_origin_of_role`'s docstring and in the `canonical_store_protected` text. The 9d63a29a docstring and comment that made the claim are gone with the relaxation. |
| I3 Important: the clearing command is circular for seats | Resolved by B1. Seats verify through the same forced re-fetch, so a fresh seat login binds. "Log in again" appears only where it clears the refusal (credential/artifact mismatch, strict-rule refusals). The client-contract refusal says that logging in again will not clear it. |
| I4 Important: the client version is not recorded | Added. `claude --version` is read once per `verify-account`, and `client_version` is journaled on `account_alias.bound`. |
| M1 Minor: moved tests do not pin their branch | Every one now has `match=` on its branch. The strict "predates" branch is exercised at integration level again. |
| M2 Minor: raw config-dir path in the refusal | Refusals use `_config_dir_fingerprint`, the INFRA-388 fingerprint. |
| F3: the 24h constant | Moot. There is no constant: the proof does not depend on the client's window. |

## Security re-critique (cf634307) disposition

| Finding | Disposition |
|---|---|
| I1 Important: an orphaned scratch has no sweep and no clearing command; a failed delete is silent and removes the only locator | Fixed. (a) `_delete_async` checks the exit status, and the directory is removed only after a confirmed delete (0 or 44). (b) Every proof sweeps `identity-refetch-*` leftovers older than the verification budget, so rerunning `verify-account` is the clearing command. (c) A `BaseException` during cleanup is caught, the delete is retried once, the directory step runs, and the exception is re-raised. Tests: `test_rerunning_verify_account_sweeps_a_sigkilled_scratch_leftover`, `test_a_cancel_during_scratch_cleanup_cannot_skip_it[1,2]`, `test_a_failed_scratch_delete_keeps_the_directory_for_the_sweep`, `test_the_production_scratch_delete_confirms_its_exit_status`. |
| M1 Minor: the `delete_scratch` guard checks the name only | Fixed. The path must be absolute and its parent must be named `identity-refetch` (`is_harness_scratch_dir`). The only other accepted shape is a renewal snapshot under `credential_renewal/snapshots`. The relative, wrong-parent, `..`, case-folded and seat-directory cases are tested. |
| M2 Minor: the scratch write bypasses the B1 write predicate without saying so | Fixed. The proof asserts `_store_kind(scratch) is None` (and the scratch shape) before any copy or write. `_assert_writable_seat_store`'s docstring names the exception. Test: `test_a_scratch_root_inside_a_canonical_store_is_refused_before_any_write`. |
| M3 Minor: copy and pre-check errors are untyped and carry a path | Fixed. They become typed `account_identity_unverified` refusals that show the config-dir fingerprint. A budget refusal passes through unchanged. Test: `test_a_scratch_copy_error_is_a_typed_refusal_without_a_path`. |
| M4 Minor: the conftest guard covers one function | Fixed. An autouse fixture refuses the real `claude`/`security` at `subprocess.run`/`Popen`, `asyncio.create_subprocess_exec` and `os.exec*`. Test: `test_no_test_can_spawn_the_real_claude_or_security`. The refused paths used in that test do not exist, so nothing could run even if the guard broke. |
| M5 Minor: the scratch directories use the default mode | Fixed. Scratch, scratch-root and snapshot directories are created 0700. Test: `test_scratch_copies_are_created_owner_only`. |
| D1 Decision: strip refresh fields by name (denylist) vs an allowlist | Accepted as recommended. The denylist stays. The only refresh keys in the codebase are `refreshToken` and `refreshTokenExpiresAt`. An allowlist could drop a field the client needs. |
| D2 Decision: keep the "occupied item" pre-check | Accepted as recommended. It is kept because it makes a 32-bit service-suffix collision fail safe: a foreign item is never overwritten or deleted. |
| Fences, pre-existing: renewal's snapshot item keeps the current refresh grant | Fixed here (see Change). This closes a pre-existing violation of the one-holder-per-refresh-grant rule. Tests: `test_a_settled_snapshot_deletes_its_own_live_item_before_the_directory`, `test_a_failed_snapshot_item_delete_keeps_the_directory_for_the_sweep`. |

## Operator decisions

1. **A mismatched store at 24 hours or older binds the credential's
   account.** The instruction was "A-credential/B-config refuses at every
   stamp age". Past 24 hours the canonical's own turn re-fetches, and the
   native client rewrites `.claude.json` to A. The strict rule on main
   then binds A, which is the account the credential belongs to. B is
   never bound at any age. Refusing here would need a new "the account
   changed across the probe" rule. That rule would also refuse the
   client's own repair. Recommendation: keep the rule on main.
2. **Cost.** On the fresh-profile branch, verification runs one extra
   minimal haiku turn, and only there.
3. **Renewal's snapshot keychain item: resolved.** The follow-up was
   taken here. See Change and the re-critique disposition.
4. **Live acceptance.** This still has to be checked on a real account:
   log in to a canonical directory, then run `verify-account` within
   minutes. It was not run here (credential safety).

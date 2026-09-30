# INFRA-535 part B: stale credential preservation

Problem: `account-switch begin` for the AO Builder seat (max-c) was
refused `preserved_credential_conflict`. The seat-preservation vault held
a credential under max-c's account key (`a96b3538f6ba8c47`) that the
harness had preserved from other seats on Sep 20 (journal sequences
112366 and 112526). Later the operator logged max-c in. The seat's new
complete login (credential version `80f0…`, `account_alias.bound` at
201795) could therefore never be preserved. `preserve` refuses to
overwrite a differing item, and nothing could clear it.

Scope: only the seat-preservation vault (`preserve` / `read_preserved`
/ `delete_preserved` under an account key) and its callers in
`AccountSwitch._preserve_seat_credential`. The following are unchanged:

- canonical credential stores;
- the renewal fence (INFRA-388/434);
- adoption, resume and settlement logic.

## Staleness evidence

Stale is decided from journal sequences and credential versions, never
from a clock. P is the vault item and C is the complete credential in
the store that `preserve` is about to copy from. The caller has already
proven that C belongs to the vault key's account. Rule 1 proves it with
the switch's own verified seat probe. Rule 3 proves it with its
source-profile probe. `retire-preserved` proves it with a fresh causal
turn.

| Cause | Evidence |
| --- | --- |
| `no_refresh_grant` | P has no `refreshToken`. It can never be the account's complete credential. |
| `superseded_by_later_login` | The provenance sequence `p` is the newest journal record of `_live_version(P)` as the vault item under that key: a `store_adopt_intended` or `store_adopted` `preserved_credential_version`, or an earlier receipt's `replacement_credential_version`. The journal records the source store holding a version other than `_live_version(C)` at some sequence `>= p`. A store holds one credential at a time, so C entered that store after P was preserved. This does not prove that P's refresh grant is dead. The retirement is safe for a different reason: the account keeps a complete credential, namely the verified replacement C, which stays in its store and becomes the vault item. |
| `operator_verified` | Only from `retire-preserved`: an operator, a reason, and this command's own causal verification of the store's account (UUID fingerprint recorded). |

The source-store records counted as "held version V" are the exact
payload fields the switch journal already writes:

- `destination_verified.seat_credential_version`;
- `store_adopted.after_credential_version`;
- `mirror_refreshed` / `mirror_restored.destination_credential_version`;
- `rolled_back.restored_credential_version`;
- `bound.credential_version`;
- `superseded_by_login.live_credential_version`, when `seat_alias` is
  the store;
- a seat-kind destination's `destination_credential_version`;
- `account_alias.bound(seat:alias).credential_version`.

Why sequences: event timestamps and `expiresAt` are wall-clock and can
be skewed. A replaced item may also carry a later expiry than its
successor. Journal sequences are totally ordered and are written in the
same transaction as the fact they record.

The max-c case:

- P (`a4833b…`) has provenance sequence 112526.
- Seat max-c is journaled holding the harness mirror `4369…` at 185643
  (`store_adopted`) and 189476 (`bound`).
- 189476 is at or after 112526, and `4369…` is not `80f0…`, so P is
  retired as `superseded_by_later_login`.

The account never loses its only complete credential. Retirement needs a
complete C of the same account. C remains in its own store and becomes
the vault item. When P is complete and nothing proves it older, the
switch still refuses.

C is bound to the verification by one check. The caller passes
`expected_version`, the exact credential version whose account it
verified:

- rule 1 passes the switch's verified seat version;
- rule 3 passes the source store read taken just before its probe;
- `retire-preserved` passes the post-probe read.

`_retire_stale_preserved` re-reads the store. If the store now holds
any other version, for example after a login to another account during
the probes, it refuses `source_account_changed` before writing anything.
The refusal names `hermes-orchestrator account-switch resume
--switch-id …` (or `abandon`), or, outside a switch, a re-run of
`retire-preserved`. Both re-verify the store.

## Changed operations

### 1. Preservation inside a switch (`_preserve_seat_credential` → `_retire_stale_preserved`)

- **Entry point.** `AccountSwitch.execute` / `resume`
  (`account-switch begin` / `resume`) → `_adopt_store` →
  `_preserve_seat_credential`. The retirement runs before rule 1's
  `preserve` from the seat store and before rule 3's `preserve` from the
  source profile. Rule 2 used to refuse a vault item that had no refresh
  grant. It now falls through to rule 3, which retires the item in
  favour of the source profile's verified complete credential.
- **State change.**
  1. Transaction A, `BEGIN IMMEDIATE`, journal only: one
     `account_preservation.retired` event on aggregate
     `account_preservation:<account_key>`. It carries:
     - the cause, the source alias and the switch id;
     - the retired and replacement credential versions, grant versions
       and ISO `expires_at`;
     - the retired completeness flag;
     - the provenance and lineage sequences.

     It carries no secret material. The event sits on its own aggregate
     so that it never moves the switch aggregate's revision (the
     adoption CAS read it earlier).
  2. Transaction B is the fenced `BEGIN IMMEDIATE` that every `preserve`
     uses (`_assert_writable_seat_store`). It re-reads the source and the
     vault, then runs `delete_preserved(key)` followed by
     `preserve(source, key)`.
  3. The caller's existing `preserve` then runs as an idempotent no-op.
- **Identity checks.**
  - The vault key is the verified account fingerprint (orgId|email
    digest).
  - P and C are compared by `_live_version` (the access-token digest) and
    by `_grant_version` (access digest plus refresh presence plus refresh
    digest).
  - The receipt is keyed by the exact (retired grant, replacement grant)
    pair.
  - Transaction B requires the source to still hold the replacement
    grant, and the vault to still hold the retired grant (or the
    replacement, or nothing).
- **Retry and recovery.**
  - **Replay** after success: the vault item equals C as a whole
    object, so the method returns at once. No transaction or event is
    written. Correction 0aff0246 packet 4: the early return compares the
    full credential, not only the grant version. A vault item with the
    same tokens but different metadata (for example
    `subscriptionType`, `rateLimitTier` or `scopes`) is therefore still retired and
    replaced, and the next run replays with zero writes.
  - **Replay after a crash following the receipt:** the same receipt is
    found by its grant pair, so no duplicate is written, and transaction
    B converges.
  - **Crash between `delete_preserved` and `preserve`:** the vault is
    empty. The pending receipt naming the replacement grant is found and
    the preserve is finished.
  - **Unknown write outcome:** `_CredentialWriteOutcomeUnknown` maps to
    the existing `_refuse_unknown_write`. Its mutations are keyed
    `<receipt id>:delete_preserved|preserve`, so a still-running prior
    call is never duplicated.
- **Refusal behaviour.** Each case below is `preserved_credential_conflict`:
  - **P is complete and not proven stale:** zero writes. The message
    names `hermes-orchestrator account-switch retire-preserved --alias
    <source alias> --by <who> --reason <why>` and then `account-switch
    resume --switch-id <id>`.
  - **An open switch journaled P as its rollback source** (its
    `store_adopt_intended` names this key with a preserved version):
    zero writes. The message names that switch's `resume` and `abandon`.
    A rollback restores the exact vault item, so the item is never
    retired under an open switch.
  - **The vault or source changed between A and B** (competing
    mutation): no store write. The receipt stays and records a decision,
    not an effect. A retry re-reads both stores.
  - **Store `RuntimeError`:** refused as before. The refusal now also
    carries `switch_id`.

### 2. `retire-preserved` (new clearing command)

- **Entry point.** `hermes-orchestrator account-switch retire-preserved
  --alias A --by WHO --reason WHY` (also reachable as `python -m
  hermes_orchestrator.account_switch retire-preserved …`). It calls
  `AccountSwitch.retire_preserved`.
- **State change.** The same receipt and fenced vault write as operation
  1, with cause `operator_verified` unless the journal already proves
  `no_refresh_grant` or `superseded_by_later_login`. The receipt records
  `by`, `reason` and the verified account UUID fingerprint.
- **Identity checks.**
  1. The seat store must be complete.
  2. `_probe_verified("seat", A, require=True)` runs, the same causal
     native turn `verify-account` uses.
  3. The store is re-read and must still be complete. That read's
     version is the only replacement the retirement accepts; a store
     that changes after it refuses `source_account_changed`.
  4. Correction 0aff0246 packet 2: after that read, the seat's identity
     artifact is snapshotted again. Its account UUID fingerprint must
     equal the fingerprint the probe verified. Otherwise a login to
     another account landed between the probe and the read, and the
     command refuses `source_account_changed` before any receipt or
     vault write. The refusal names the retry command
     (`account-switch retire-preserved --alias A --by … --reason …`).
  5. The key is the verified identity's fingerprint, the key `preserve`
     uses, so only that account's item is touched.
- **Retry and recovery.** Replay (the vault already holds the store's
  credential) returns `replay: true` with zero events and zero deletes. An
  interrupted run is finished by the next run, or by the switch's own
  `resume`.
- **Refusal behaviour.** Every refusal writes nothing:
  - `destination_unknown_alias`;
  - `source_credential_unavailable` (the seat store is not complete; the
    item may be the only complete credential);
  - the probe's own refusals;
  - `source_account_changed` (the store changed after the post-probe
    read, or the identity artifact no longer names the verified account
    after that read);
  - `preserved_credential_conflict` naming an open switch that holds the
    item.
- **Why a new subcommand.** `audit-stores` is contractually zero-write
  (INFRA-388 B5). `verify-account`'s contract is alias binding with a
  zero-write replay when the binding already names the UUID. Neither
  covers a vault mutation. The new subcommand reuses `verify-account`'s
  verification primitive and nothing else.

## Section-2 cases

| Case | Chosen | Test (tests/test_account_switch_preservation.py) |
| --- | --- | --- |
| Normal success | yes | `test_preserved_item_without_refresh_grant_is_retired_and_begin_proceeds`, `test_rule_three_retires_an_incomplete_item_for_the_source_profile`, `test_item_superseded_by_a_later_login_is_retired`, `test_cli_retire_preserved_prints_a_non_secret_receipt` |
| Duplicate or replay | yes | `test_unproven_complete_item_refuses_zero_writes_naming_retire_preserved` (the retire replay writes zero events), `test_retire_preserved_replaces_an_item_differing_only_in_metadata` (replaced once, then a zero-write replay), CLI replay in `test_cli_retire_preserved_prints_a_non_secret_receipt`, one receipt after resume in the interrupted test |
| Stale input | yes | `test_lineage_older_than_the_preservation_proves_nothing`, `test_unproven_complete_item_refuses_zero_writes_naming_retire_preserved` (zero writes, names the command, resume re-refuses with zero events), `test_cli_retire_preserved_refuses_an_access_only_seat`, existing `test_preserve_refuses_a_differing_existing_preserved_item` (updated) |
| Interrupted external action | yes | `test_interrupted_retirement_converges_on_resume_with_one_receipt[delete_preserved\|preserve]` |
| Competing mutation | yes (store level) | `test_a_competing_vault_change_refuses_without_writing`; a store changed between verification and retirement: `test_rule_one_refuses_when_the_seat_store_changes_before_retirement`, `test_rule_three_refuses_when_the_source_store_changes_after_its_probe`, `test_retire_preserved_refuses_when_the_seat_store_changes_after_probe`, `test_retire_preserved_refuses_a_login_landing_between_probe_and_read` (another account's login lands on the post-probe read: receipts, vault and event count unchanged). The journal side needs no two-connection test: the receipt is keyed by its grant pair, and the vault write re-checks the vault under the fence. |
| Follow-on lifecycle | yes | `test_item_an_open_switch_would_restore_refuses_naming_that_switch` (a rollback source is never retired). Resume completes after `retire-preserved`. |

## Search for an analogous mechanism

Searched `account_switch.py`, `credential_renewal.py`, `seat_store.py`,
`channel_trust.py` and `builder_seats.py` for `delete_preserved`,
`retire`, `retired`, `supersed*`, `preserved_credential`, and for
receipt events on per-key aggregates.

- **Vault retire or replace: nothing analogous.** `delete_preserved`
  existed on the port but was never called by `AccountSwitch`.
  `credential_renewal.py` calls it only for harness scratch and snapshot
  keys (INFRA-388/434, out of bounds).
- **Receipt shape: extended the `account_alias.bound` pattern.** That is
  a per-key aggregate (`account_alias:<kind>:<alias>`) carrying versions
  and fingerprints, never secrets. The same shape is used by
  `channel_trust_anchor.retired` and `builder_seat.retired`: a retirement
  event on the retired thing's own aggregate, with replay found by
  identity.
- **"A complete credential over a known version is a login":** reused
  the precedent of `account_switch.superseded_by_login` and
  `_expect_seat_store` / `_LoginDetected`. The lineage query reads
  exactly the version fields those paths already journal.
- **Clearing-command pattern:** follows `superseded_by_hand_back` and
  `alias_reassigned`, whose refusals name the supported command
  (`abandon`, `verify-account --reassign --reason`).

## Caveats

- **Copying breaks the lineage argument.** If C reached a store by being
  copied rather than minted by a login (for example a hand copy between
  profiles), "the store held something else later" does not prove C is
  newer than P. The harness never copies complete credentials between
  seat stores; rollback restores the vault item itself.
- **Changed config dirs are not tracked.** Lineage is keyed by alias. If
  an alias's `config_dir` is reconfigured, the older records describe a
  different store.
- **The receipt can exist without its effect.** When transaction B
  refuses (competing change or store error), the receipt records the
  decision but the vault is unchanged. A retry either completes it or
  re-decides for a different pair.
- **Rule 3b leaves an incomplete item in place.** A seat whose mirror
  came from a stored login and whose vault item has no refresh grant now
  proceeds through rule 3b, which writes nothing. The incomplete item
  stays, unused. Rule 3b's rollback never reads the vault.
- **Canonical source changes the refusal reason.** A seat whose newest
  switch mirrored a canonical account that is no longer complete, with an
  incomplete vault item, now refuses `source_credential_unavailable`
  instead of `preserved_credential_conflict`.

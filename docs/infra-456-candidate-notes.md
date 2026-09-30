# INFRA-456 candidate notes

The passive identity-change notice:
`src/hermes_orchestrator/stored_login_drift.py`. It was descoped from
INFRA-416 acceptance 2. INFRA-416's duplicate detector
(`identity_notice.py`) is not changed.

## What it answers

INFRA-416 asks whether two aliases are one account. This notice asks a
question about one alias over time: does the alias's stored login still
name the account it named before, or the account a deliberate login put
there? If neither, the stored login changed and nobody declared it. That
raises one non-gating operator decision. A change that a deliberate login
explains raises nothing.

## Design (the two prerequisites the issue names)

1. **A deliberate login is a journaled event (acceptance 1).** The event
   is `account_alias.bound` for the stored-login directory. It is matched
   on `config_dir_fingerprint`, not on kind or alias. Every deliberate
   identity change already writes it, through the one writer
   `AccountSwitch._journal_alias_binding`:
   - `verify-account` after a native `/login` (the operator's step),
   - a completed account switch's seat rebind,
   - the manual-login supersede path.

   No new login hook was added. A native `/login` still writes nothing
   by itself. Verifying the login is what journals it as deliberate. A
   `/login` that nobody verifies is the case the issue wants flagged.
2. **A durable identity per alias (acceptance 2).** The tick records the
   event `stored_login.identity_recorded`, keyed on alias and
   `config_dir_fingerprint`, with fields `account_uuid_fingerprint` and
   `reason`. This is the "durable per-alias last-seen fingerprint"
   option, chosen explicitly, so the tick is not read-only. It records a
   baseline only in three cases:
   - first sight (`first_seen`, trust on first use),
   - a change that a binding explains (`deliberate_login`, which carries
     `binding_event_id`),
   - an operator's answer (`operator_acknowledged`, which carries
     `decision_id`).

   The alternative was to require an `account_alias.bound` for every
   alias. It was rejected for two reasons. Nothing forces an operator to
   run verify-account. And in the non-seats layout a switch's seat rebind
   can come before the native client re-fetches `.claude.json`, so
   comparing against the binding directly would flag a switch that was
   intended.

## Changed operations (review contract)

### `cli._stored_login_drift_tick` → `stored_login_drift.notice_identity_changes`

- **Entry point.** The daemon's credential maintenance tick
  (`cli._daemon_credential_renewal_tick`). It runs as its own step,
  wrapped in `suppress(Exception)`, right after INFRA-416's notice. It is
  rate-limited by `STORED_LOGIN_DRIFT_INTERVAL_SECONDS` (300 s). It uses
  the `LaunchProfiles` the tick already loaded, and reads one directory
  per alias from `registry_for_stored_logins`:
  - the canonical `config/accounts.yaml` directory when `seats.yaml` is
    enabled,
  - the `profiles.yaml` directory otherwise.

  It never reads the seat-private launch directory.
- **Reads.** Two sources, nothing else. Detection never runs a native
  turn, never touches a credential store or the Keychain, and never
  spawns a subprocess.
  - The alias's `.claude.json` field `oauthAccount.accountUuid`, read
    through `ClaudeJsonUsageCache` (the same read INFRA-416 uses) and
    turned into a fingerprint with `_identity_fingerprint`.
  - The journal.
- **State change.** Each alias gets at most one transaction per step.
  Every write happens on the same connection as the rows it depends on.
  - First sight: one baseline event.
  - Identity equals the baseline: nothing. If a notice is pending for
    that baseline, it is resolved as `cleared` (the change was undone),
    with one `credential_identity_change_notice.resolved` event carrying
    `resolved_by`.
  - The identity changed and the newest binding for this directory names
    the new identity: one `deliberate_login` baseline, plus resolution of
    any pending notice, in one transaction.
  - The identity changed and no binding explains it:
    - one decision in category `credential_identity_changed`, which is
      non-gating and laneless,
    - its `operator_decision.raised` event,
    - one `stored_login.identity_changed` event recording the observed
      fingerprint and the `decision_id`.

    All three are written in one transaction. The baseline does not
    move.
  - The operator **approved** the notice ("Mine") and the change still
    stands: the baseline moves to the fingerprint the change event
    observed, not to whatever the document says now. A second change
    that lands between the raise and the answer therefore raises its own
    notice.
  - The operator **rejected** it ("Not mine"): the baseline stays where
    it was. The tick is quiet while the document still shows the
    rejected account. If it later shows yet another account, a new
    notice is raised (same key, new row). Restoring the original account
    resolves that one as `cleared`.
  - An **unfinished account switch** of this seat onto exactly the
    current identity: nothing is raised and nothing moves. This applies
    only to a `seat`-kind directory, the one a switch rewrites. The test
    is an open switch (`_open_switches_on`, the same query every switch
    guard uses) whose `source_alias` is this alias and whose newest
    `account_switch.destination_verified` names this fingerprint. A switch
    binds only on completion, so without this rule a switch stuck in
    `adoption_uncertain` (INFRA-370, the live max-c -> max-a shape) was
    flagged. Once the switch completes, its binding moves the baseline.
    If it is abandoned, the seat's own account comes back, and that is
    the baseline again.
- **Identity checks.** Deduplication uses the `request_key`
  `credential_identity_changed:<alias>:<baseline event_id>`. It contains
  no identity. Uniqueness comes from the pending-`request_key` partial
  unique index (migration 0061). "Explained" means that the newest
  `account_alias.bound` whose `config_dir_fingerprint` equals this
  directory's names this exact `account_uuid_fingerprint`. A binding of
  any other directory explains nothing (tested).
- **Replay and competing mutations.** A replay writes nothing. It plans
  on durable state without opening a transaction, so a quiet tick opens
  none. Every write plans again inside its own `BEGIN IMMEDIATE`, so two
  passes on two connections still produce one baseline per alias and one
  notice (tested with threads). An `IntegrityError` or `DecisionRefused`
  from a concurrent writer is taken as "the other writer won".
- **Refusal and no news.** A missing, unreadable, malformed or
  identity-less document writes nothing, and it never cures a pending
  notice.
- **What it never does.**
  - It writes no credential, login document or binding.
  - It gates nothing. The category was added to both
    `NON_GATING_DECISION_CATEGORIES` and `LANELESS_DECISION_CATEGORIES`
    in `operator_decisions.py`.
  - The decision row and its raised event carry alias names only. The
    16-hex fingerprints appear only in this module's two journal events,
    which is the same shape `account_alias.bound` already journals. A
    test scans every table and stderr for raw identities, and scans
    decision rows and all other events for fingerprints.

### Clearing step (acceptance 4)

The tick works out which `verify-account --kind` binds exactly the
stored-login directory, using the same composition as
`account_switch._default_factory`:

- `seat` when that directory is the alias's LAUNCH directory
  (`load_launch_profiles(...).registry`).
- `canonical` when `registry_for_stored_logins` moved the alias onto its
  `config/accounts.yaml` directory.
- none otherwise. This is `config/seats.yaml` enabled with the default
  `stored_logins: profiles`. There the stored login is the `profiles.yaml`
  directory, while `--kind seat` binds the seat-private launch directory,
  so a binding could never match. (An alias missing from `accounts.yaml`
  under `stored_logins: accounts` is not this case: `launch_dir` keeps it
  on its `profiles.yaml` directory, so `--kind seat` does bind it. That
  is tested.)

When a kind binds the directory, the notice names this command, which
journals the login as deliberate:

```
python -m hermes_orchestrator.account_switch verify-account --kind <seat|canonical> --alias <alias>
```

Use `--kind canonical` when `seats.yaml` stores logins in
`config/accounts.yaml`. There the command may refuse with
`alias_reassigned`, which means the alias was bound to the previous
account. In that case add `--reassign --reason '<why>'`. The next tick
finds the binding, moves the baseline and resolves the notice as
`cleared`.

When no kind binds the directory, the notice does not name
`verify-account`. It names approving the notice instead:
`hermes-orchestrator hermes-command --json '{"intent":
"apply_operator_decision", ..., "status": "approved", ...}'`. That records
the observed account as the expected one. In that layout the approval is
the only way to journal a login as deliberate, so every `/login` there
raises one notice. That notice is the declaration step.

Only an **approved** answer moves the baseline. A rejected answer never
accepts the rejected account.

## Tests

`tests/test_stored_login_drift.py`, 19 tests. Every test goes through the
real daemon tick. The fixtures are schema-shaped `.claude.json` documents
with distinct account UUIDs and Date-bearing `profileFetchedAt` stamps.
Deliberate logins go through the real `AccountSwitch.verify_alias`, using
the fake store and fake native client from `tests/test_account_switch.py`.

- First sight records one baseline per alias, and replay writes nothing.
- Unreadable documents are no news.
- A deliberate login (a fresh `/login`, then `verify-account`) is not
  flagged. The baseline moves to `deliberate_login`, and replay writes
  nothing.
- A binding of another directory explains nothing.
- A silent swap is flagged once: one decision, one raised event and one
  change event. Two more ticks write nothing.
- The notice gates nothing and wakes nothing.
- `verify-account` clears the notice, and a later swap raises a new
  notice under a new key.
- Undoing the swap resolves the notice. An unreadable document never
  cures it.
- An operator's answer acknowledges only the change it described. An
  answer on a change that was already undone moves nothing.
- With seats enabled, the canonical stored login is compared. A change to
  the seat-private document raises nothing, and the notice names
  `--kind canonical ... --reassign`.
- With `stored_logins: profiles`, the notice never names
  `verify-account --kind`. A real `verify-account --kind seat` (which
  binds the launch directory) leaves the notice pending. Approving it
  through the real `hermes-command apply_operator_decision` clears it,
  and replay writes nothing.
- An alias missing from `accounts.yaml` is named `--kind seat` (its
  launch directory is its stored-login directory), and running that real
  `verify-account` clears its notice.
- A rejected notice keeps the baseline. Replay is quiet, a further
  account is news again, and restoring the original account resolves it.
- A switch left open in `adoption_uncertain` (the real `AccountSwitch.execute`
  through the production barrier composition), followed by the seat's
  document naming the destination, raises nothing and moves nothing. A
  different account in the same seat is still flagged.
- The tick is passive: guards on subprocess, exec/spawn, the credential
  store, the Keychain and `verify_alias`.
- Two concurrent passes write once.
- `DELIBERATE_LOGIN_EVENT` is the same as `account_switch._ALIAS_BOUND`.

`tests/test_identity_notice.py`: the fixture now also stubs
`_stored_login_drift_tick`, in the same way it already stubs the renewal
step. INFRA-416's tests pin its own rows and journal entries exactly, and
this step is tested separately.

## Caveats and follow-ups

- **Trust on first use.** The identity the tick sees first is accepted
  without a flag, even if a binding for the directory names another
  account. That mismatch may be a switch whose re-fetch has not landed
  yet, so it is not flagged. Drift that happened before this landed is
  not detected.
- **Follow-up: INFRA-416's clearing step should gain a `verify-account`
  step.** INFRA-416's clearing step is a bare native `/login` in the
  stored-login directory. That `/login` always raises this notice unless
  `verify-account` follows it, or, in a layout where no kind binds the
  directory, until the notice is approved. Fixes 1 and 3 do not make
  this moot. INFRA-416's text was left unchanged, because its critique
  B-1 test pins that `verify-account` does not appear in its
  recommendation. Once that test allows it, INFRA-416's recommendation
  should add the step this notice names.
- **Rejected notices.** After a rejection, the rejected account itself
  stays quiet until the baseline moves. The operator has answered for
  that account.
- **Stale notices.** A notice for an alias whose stored-login directory
  changed in config, or whose alias was removed, is left pending and ends
  only when answered.
- **No overlap with INFRA-434.** This change does not touch
  `account_switch.py`. It imports `_config_dir_fingerprint` and
  `_identity_fingerprint` read-only.

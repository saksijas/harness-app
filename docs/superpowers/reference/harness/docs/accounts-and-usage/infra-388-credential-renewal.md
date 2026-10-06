# INFRA-388 slice C: automatic renewal of access-only seat mirrors

`src/hermes_orchestrator/credential_renewal.py` is the daemon-side owner
that renews a seat's access-only credential mirror before it expires.
It composes only the existing public surface: `CredentialStorePort`
(read), `AccountSwitch.refresh_mirror` (the one write path, with its own
write-ahead intent, receipt and reconciliation), the login-artifact
`IdentityEvidencePort` (`ProfileFetchedAtEvidence`, read-only),
`ProfileRegistry`, the `account_switch.bound` / `account_alias.bound`
journals and `open_switch_for_cell`. It never calls
`AccountSwitch.verify_alias` (Sol correction b1781394 packet 3: that
operation runs a paid, credential-refreshing native turn). It never
touches `profile_capacity_observations`: login expiry is a credential
fact, never a usage-limit observation.

## Entry points

- Daemon: `cli._maintenance` calls `_credential_renewal_tick` as its
  last step under its own `suppress(Exception)`, wired only when
  `settings.cmux` is present (the composed `AccountSwitch` carries the
  cmux adoption barrier, exactly as `build_response_watchdog` composes
  it). The owner is rebuilt every tick; all of its state is the journal.
- Operator: `hermes-orchestrator credential-renewal --project P
  [--dry-run] [--json]` runs one identical pass and prints the report;
  exit 2 without cmux configuration, exit 1 when any grant refused.

## Per-tick contract

1. **Selection (read snapshot).** The newest `account_switch.bound` per
   seat alias, joined to its `begun` row (cell) and `project_cells`
   (project filter). A seat is due when its LIVE store is access-only
   (no `refreshToken`) and `expiresAt - now < lead_seconds` (3h). A seat
   holding a complete credential is never selected (`complete_credential`):
   its own process refreshes natively, and two refreshers on one grant is
   the refresh-token rotation hazard. Seats group by the SOURCE STORE:
   `(destination_kind, destination_alias)`. Each row's fingerprint
   representation (`account_uuid_fingerprint` on rows written from
   INFRA-388 B2 on, the legacy `account_fingerprint` otherwise) is
   carried for the passive identity validation and as a report label only
   -- it is
   never the grant identity (Sol correction 71a462c7 packet 4), so a
   legacy row and a new row for one source form ONE grant.
2. **One owner per grant.** `credential_renewal.claimed` on aggregate
   `credential_grant:<kind>:<alias>:<source config-dir fingerprint>`
   carries `claim_token`, `expires_at` (TTL 600s), `owner {pid, host,
   session}` and `source_config_dir_fingerprint`. It is taken inside one
   `BEGIN IMMEDIATE`: the newest open ownership event (`claimed` /
   `takeover` / `renewed` not closed by a later `released`) is read; a
   live one refuses `claim_held` with zero writes; an expired one is
   taken over by the NOT-EXISTS-guarded `credential_renewal.takeover`
   CAS (the `lead_rotation._claim_attempt` idiom).
3. **The ownership fence (packet 4).** Immediately before EVERY external
   effect -- the native trigger and each `refresh_mirror` -- `_fence`
   re-asserts inside one `BEGIN IMMEDIATE` that the newest open ownership
   event carries this owner's `claim_token` and an unexpired lease;
   otherwise the owner reports `claim_lost` and writes NOTHING (a lost
   owner is not the owner: it journals nothing, not even a refusal). When
   less time remains on the lease than the effect's own bound
   (`trigger_timeout_seconds`, 120s, for the trigger; `effect_budget_seconds`,
   the switch's 180s adoption deadline, for a mirror) the lease is renewed
   in the same transaction: `credential_renewal.renewed` with `expires_at
   = now + TTL` under the same token (a contender reads the renewed
   expiry). An EXPIRED owner never renews and never continues, even
   before any takeover. Both bounds must stay below the TTL
   (constructor-enforced), so no effect can outlive the lease that fences
   it. The trigger's fence additionally journals the durable trigger
   intent (see "Trigger effect state" below).
4. **Under the claim: settle, validate, ONE measured refresh, prove
   (correction b1781394 packets 3 and 4).** The source store is read.
   Empty access+refresh -> `grant_revoked`; unreadable ->
   `source_store_unavailable`. A predecessor's unsettled trigger intent
   is settled FIRST from that live read (`trigger_landed` on its behalf
   when the version advanced -- this claim then never triggers;
   `trigger_abandoned` otherwise). If the source is within the lead: a
   live seat-kind source is `source_seat_live`; a source without a
   refresh grant is `source_credential_incomplete` (nothing native could
   renew it); `refresh_trigger: none` is `native_refresh_unavailable`
   (recognized the same way, before any effect); then the source is
   VALIDATED PASSIVELY -- zero native invocations, zero writes: the
   durable `account_alias.bound` binding of `(kind, alias)` and the
   directory's login artifact (`.claude.json` `oauthAccount.accountUuid`,
   through the composed `IdentityEvidencePort`) are read and compared --
   a canonical alias never bound is `source_identity_unverified` (cause
   `alias_unbound`; renewal never binds one implicitly), a seat alias
   never bound is validated against its UUID-carrying `bound` rows only
   (a legacy row needs the binding), no artifact is
   `source_identity_unverified` (`login_artifact_missing`), an artifact
   naming another account than the binding is `source_identity_changed`
   (cause `alias_reassigned` for a canonical alias, `login_changed` for
   a seat), a binding whose `config_dir_fingerprint` no longer names
   this store is `config_dir_changed`, and the validated account must be
   what the seats' `bound` rows recorded (a UUID row compares
   `account_uuid_fingerprint`; a legacy row compares its
   `account_fingerprint` with the one the binding pairs with that UUID).
   Every drift is journaled, released, zero store writes, trigger never
   invoked -- a reassigned or re-logged-in account is never mutated
   before refusal. Then exactly ONE causally measured native refresh
   runs: the fence transaction journals `trigger_intended` BOUND to the
   source as validated (Sol correction 92bae938 packet 1:
   `expected_source_grant_version` -- `account_switch._grant_version`,
   the access version plus refresh-grant presence and digest --
   `source_account_uuid_fingerprint` from the passive artifact, and
   `source_binding_sequence`, the durable `account_alias.bound` row);
   the owner takes a FRESH passive re-read of the store and the login
   artifact (zero native calls) and the invocation fence -- the last
   statement before the subprocess (below) -- compares all three with
   the intent inside its own `BEGIN IMMEDIATE`: any drift settles the
   intent `trigger_abandoned` (cause `source_drift_before_trigger`,
   `origin` = `alias_binding` / `credential` / `login_artifact`, in that
   order of checking) in that transaction and refuses the typed
   `source_identity_changed` with the same cause and origin -- nothing
   invoked, no store written, no mirror touched; otherwise the same
   transaction journals the durable invocation START
   (`trigger_started`, packet 2), the configured trigger runs under the
   scrubbed environment, the source is re-read and the intent settled
   (`trigger_landed` / `trigger_abandoned`, naming the start); a not-logged-in result is
   `grant_revoked`; anything short of a NEW credential version AND a
   later `expiresAt` is `grant_refresh_failed` (a raising trigger is
   journaled by exception class name only; a killed subprocess --
   `profiles.ProbeTimedOut` -- adds cause `probe_timed_out`); then the
   SAME account is proven from the artifact THAT turn rewrote
   (`ProfileFetchedAtEvidence`: `profileFetchedAt` strictly advanced
   past the pre-turn snapshot, not before the turn started, not
   future-dated) -- `source_identity_unverified` (cause
   `unproven_after_trigger`) when the rotation cannot be attributed to
   this turn, `source_identity_changed` (cause `changed_after_trigger`)
   when the artifact names another account; either way no mirror ever
   receives the token. No second paid turn is run by the owner. If the
   source is already fresh (a previous owner refreshed it before
   crashing) the trigger is skipped, so a grant is refreshed exactly
   once across restarts; the identity is still validated passively
   before mirroring, and `refresh_mirror` runs its own causal pre-write
   proof. Each refusal is journaled as `credential_renewal.<reason>` on
   that grant only and released in the same transaction; no store is
   written.
5. **Mirrors.** For each seat of the grant whose `bound` row names the
   proven account (any other row is recorded `source_identity_changed`
   per seat and skipped): the fence runs, then a cell with an open
   switch is skipped `switch_open`; otherwise
   `AccountSwitch.refresh_mirror(switch_id)` runs and its phase
   (`mirror_refreshed` / `mirror_current`) or typed refusal reason is
   recorded per seat. An unexpected exception here propagates (crash
   model): the claim stays held until its TTL, and the next owner's
   takeover plus `refresh_mirror`'s own replay converge.
6. **Completion.** `credential_renewal.completed` (source version and
   expiry before/after, `source_account_uuid_fingerprint`,
   `trigger_invoked`, per-seat outcomes) and `credential_renewal.released`
   commit in one transaction under an ownership CAS; a claim taken over
   underneath reports `claim_lost` and writes nothing.

`--dry-run` performs step 1 only and writes nothing.

## Per-operation contract (correction b1781394 packets 3/4; e522c4c1 packets 1/2)

| Operation | Native invocations | Journal | Store writes |
| --- | --- | --- | --- |
| Selection (`_select`, `--dry-run`) | none | none | none |
| Claim / takeover (`_claim`) | none | `claimed` or `takeover`; refused `claim_held` (cause `trigger_pending` while an unsettled intent without a start has not passed its deadline; cause `trigger_started` while an unsettled intent's `trigger_started` row has not passed its `invocation_window_ends_at`) with zero writes | none |
| Predecessor recovery (`_recover_predecessor_effect`, before `_reconcile_pending_trigger` decides anything) | none | none (best-effort, no journal of its own) | none to the DB; kills the predecessor's recorded process group if still alive (`kill_recorded_process_group`, by the durable `spawn.json` beside its snapshot) and discards that snapshot (directory + ephemeral vault entries) so a very late resume finds no `.owner` fence to spawn against |
| Settle a predecessor's intent (`_reconcile_pending_trigger`) | none | `trigger_landed` (cause `predecessor_effect_landed`) / `trigger_abandoned` (cause `predecessor_effect_absent` for an intent that never started, `predecessor_start_abandoned` for a started one) -- `reconciled: true`, naming `intent_event_id`, `intent_claim_token`, `started_event_id` and `invocation_epoch` | none |
| Passive validation (`_validate_source`) | none | typed refusal + `released` on drift | none |
| Trigger fence (`_fence` with intent) | none | `renewed` when needed, then `trigger_intended` in the SAME transaction (`expected_source_version`, `expected_source_grant_version`, `source_account_uuid_fingerprint`, `source_binding_sequence`, `invocation_deadline = now + 120s + 30s`) | none |
| Credential snapshot (`_create_snapshot`, immediately before the invocation fence) | none | none (its verification result is what the invocation fence journals) | a private, intent-scoped copy: the source's COMPLETE credential (`CredentialStorePort.preserve`/`restore_preserved` under an ephemeral `renewal-snapshot-<intent_event_id>` vault entry) and its login artifact (`LoginArtifactCopier.copy`) land under `<state_dir>/credential_renewal/snapshots/<intent_event_id>/`, real on disk, with a `.owner` fence marker -- the LIVE source is never touched |
| Invocation fence (`_fence_invocation`) | none (the last statement before the runner) | `claim_lost` (no writes) when superseded, expired, settled elsewhere, already started, or a full run no longer fits before the deadline; on drift between the SNAPSHOT's own copy and what the intent expects: `trigger_abandoned` (cause `source_drift_before_trigger`, `origin`) then the typed `source_identity_changed` + `released`, snapshot discarded; otherwise `trigger_started` (`invocation_epoch`, `started_at`, `invocation_window_ends_at = started_at + 120s + 30s`, plus the snapshot's directory fingerprint and verified grant-version digest) in the SAME transaction as the checks | none |
| The trigger (`NativeRefreshTrigger.refresh`) | exactly ONE (`claude -p` under the scrubbed environment, `CLAUDE_CONFIG_DIR` pointed at the SNAPSHOT) | -- | the native client's own rotation of the SNAPSHOT only -- never the live source |
| Settle own intent (`_settle_trigger_intent`) | none | `trigger_landed` (adoption succeeded) / `trigger_abandoned` (`cause`: runner failure code, `not_rotated`, or `changed_after_trigger`), naming `started_event_id` and `invocation_epoch`, under the ownership CAS (a predecessor returning late from the call is refused here and writes nothing) | none |
| Post-refresh proof (`_prove_turn`, over the SNAPSHOT'S artifact) | none (the artifact the ONE turn rewrote) | typed refusal + `released` on drift | none |
| Adoption compare-and-set (`_finish_trigger`, after a proven rotation) | none | on a live-source mismatch: `trigger_effect_discarded` (digest only) then `trigger_abandoned` (cause `changed_after_trigger`) | a fresh live-source read must still equal the pre-trigger expected version; only then is the snapshot's rotated credential copied back (`preserve`/`restore_preserved` under an ephemeral `renewal-adopt-<intent_event_id>` entry) -- the ONE write to the live source, gated, never unconditional |
| Mirror (`refresh_mirror` per seat, fenced) | the switch's own pre-write probes | the switch's intent/receipt | the SEAT store only |
| Completion | none | `completed` + `released` under the ownership CAS | none |
| Snapshot cleanup (`_discard_snapshot`/`_discard_snapshot_dir`, on settlement; `_sweep_orphaned_snapshots`, at the next tick) | none | none | removes the ephemeral vault entries and the snapshot directory; best-effort, never gates the settlement decision |

## Trigger effect state (correction b1781394 packet 4; 92bae938 packets 1/2; e522c4c1 packets 1/2)

```
                fence txn (owner)          create_snapshot, then the invocation fence txn (owner)
 (no intent) --> trigger_intended -------> [snapshot vs. intent drifted?] --yes--> trigger_abandoned (cause source_drift_before_trigger, origin)
                   | bound to:                        |                               + source_identity_changed + released  (nothing invoked,
                   |  expected_source_version         no                               snapshot discarded)
                   |  expected_source_grant_version   v
                   |  source_account_uuid_fingerprint trigger_started (invocation_epoch, started_at,
                   |  source_binding_sequence           invocation_window_ends_at = started_at + 120s + 30s,
                   | invocation_deadline =              snapshot_directory_fingerprint, snapshot_grant_version)
                   |   intended_at + 120s + 30s       |            the ONE external call -- against the SNAPSHOT only
                   |                                  |  owner re-reads the SNAPSHOT (never the live source)
                   |                                  +----------------------> rotated? --no--> trigger_abandoned (grant_refresh_failed / ...)
                   |                                                              |yes
                   |                                                              v  prove_turn (snapshot's own artifact)
                   |                                                              v  ADOPTION CAS: fresh live-source read
                   |                                                    matches pre-trigger version?
                   |                                                     /                        \
                   |                                                   yes                          no
                   |                                                    v                            v
                   |                                        adopt (preserve/restore     trigger_effect_discarded (digest only)
                   |                                         into the live source)       + trigger_abandoned (cause changed_after_trigger)
                   |                                                    v                 -- live source untouched, snapshot discarded
                   |                                          trigger_landed (version advanced on
                   |                                           the LIVE source), snapshot discarded
                   | owner paused / crashed           |
                   v                                  v owner paused / crashed after its final fence
  takeover REFUSED (claim_held,              takeover REFUSED (claim_held, cause trigger_started)
    cause trigger_pending)                     while now < invocation_window_ends_at
    while now < invocation_deadline           |
                   |                          v  window elapsed: successor FIRST kills the predecessor's
                   |                             recorded process group if still alive and discards its
                   |                             snapshot (_recover_predecessor_effect), THEN re-reads the
                   |                             live source and settles the predecessor's start
                   v                    trigger_landed    (reconciled: true, cause predecessor_effect_landed)   -> successor never triggers
  deadline passed: successor takes      trigger_abandoned (reconciled: true, cause predecessor_start_abandoned) -> successor's own intent
  over and settles FIRST
    trigger_landed    (reconciled: true, cause predecessor_effect_landed)  -> successor never triggers
    trigger_abandoned (reconciled: true, cause predecessor_effect_absent)  -> successor's own intent
```

- Exactly one `trigger_landed`/`trigger_abandoned` names each intent
  (`intent_event_id`); `_pending_trigger_intent` is the newest intent
  without one. At most one `trigger_started` names each intent (the
  fence refuses `claim_lost` when one already exists); a settlement
  names the start it settles (`started_event_id`, `invocation_epoch`).
- **The native effect runs on a verified snapshot, never the live
  source (correction e522c4c1 packet 1).** `trigger_intended` carries
  `expected_source_grant_version` (`_grant_version`: access version,
  refresh-grant presence and its digest -- a grant replaced under an
  unchanged access token still drifts), `source_account_uuid_fingerprint`
  (the passive artifact) and `source_binding_sequence` (the
  `account_alias.bound` row, `None` for a seat alias validated against
  its UUID rows only). Immediately before the invocation fence the
  owner takes `_create_snapshot`: a private, intent-scoped copy of the
  source's COMPLETE credential and login artifact, real on disk under
  `<state_dir>/credential_renewal/snapshots/<intent_event_id>/` with a
  `.owner` fence marker -- THIS COPY is the fresh re-read (there is no
  longer a separate "read the live source again" step for the fence to
  miss). The fence re-reads the alias binding on its own connection and
  compares it, the snapshot's own grant version and the snapshot's own
  artifact fingerprint against the intent, inside its `BEGIN IMMEDIATE`.
  The first drift, in the order `alias_binding`, `credential`,
  `login_artifact`, is journaled as `trigger_abandoned` (cause
  `source_drift_before_trigger`, `origin`) in that transaction; once it
  has committed, the owner refuses the typed `source_identity_changed`
  (same cause and origin, `trigger_invoked` false), discards the
  snapshot, and releases -- no `trigger_started`, zero native calls,
  zero store writes, zero mirror writes; the reassigned account's grant
  is never rotated. A login, token, artifact, alias or config-directory
  change whose re-login lands BEFORE the snapshot's own copy is
  therefore refused before the native turn can start; one landing AFTER
  the copy cannot touch the live source at all (the turn never runs
  against it), and is instead caught by the adoption compare-and-set
  below -- **the read-to-fence residual honestly documented by
  correction 92bae938's second pass is closed**: there is no longer a
  window in which the live source could be acted on based on a stale
  passive snapshot, because the live source is never the thing the
  native process touches.
- **Adoption is a fenced, gated write, never unconditional (packet
  1(e)).** After the ONE turn proves it rotated the snapshot to the
  expected account (`_prove_turn`, over the snapshot's OWN artifact --
  never the live source's), the owner re-reads the LIVE source fresh
  and requires its version to still equal the pre-trigger expected
  version. A match adopts the snapshot's rotated credential into the
  live source (the ONE write, `preserve`/`restore_preserved` under an
  ephemeral `renewal-adopt-<intent_event_id>` vault entry) and settles
  `trigger_landed`. A mismatch means the live source moved while the
  turn ran elsewhere (on the snapshot): the live source is NOT written,
  the real provider-side rotation on the snapshot is discarded
  (`trigger_effect_discarded`, digest only -- `snapshot_grant_version_
  before`/`_after` -- so it stays explainable), and the intent settles
  `trigger_abandoned` (cause `changed_after_trigger`) -- the same cause
  that was previously only a post-turn artifact check now also covers
  this CAS, and remains the backstop for drift discovered inside the
  turn itself (a re-login landing on the snapshot's own artifact mid-turn,
  an anomalous native response).
- **The invocation start is durable (92bae938 packet 2).** The
  invocation fence (`_fence_invocation`) is the LAST statement before
  the subprocess runner: inside one `BEGIN IMMEDIATE` (serialized against
  a concurrent takeover) the owner must still hold an unexpired lease,
  the intent must still be THE pending one and not yet started, and
  `now + trigger timeout <= invocation_deadline`; the SAME transaction
  then journals `trigger_started` (`claim_token`, `intent_event_id`,
  `invocation_epoch` -- one more than the grant's prior starts --
  the expected versions, `started_at`, `invocation_window_ends_at =
  started_at + trigger timeout + margin`). A paused owner that resumes
  after a takeover refuses `claim_lost` without invoking; a paused owner
  that resumes after its deadline, even with nobody taking over,
  likewise never invokes.
- **Takeover accounts for a started invocation.** `_claim` refuses
  `claim_held` with cause `trigger_started` while a started intent's
  window has not elapsed -- the intent deadline passing never proves an
  invocation that passed its final fence cannot still begin. After the
  window the successor FIRST runs `_recover_predecessor_effect`
  (packet 2(c)/(d) of e522c4c1, below), THEN re-reads the live source
  and settles the predecessor's start: version advanced ->
  `trigger_landed` (cause `predecessor_effect_landed`; the successor
  mirrors that version and never triggers under its claim); unchanged
  -> `trigger_abandoned` (cause `predecessor_start_abandoned`) and only
  then the successor's own intent and start (the next epoch). The
  predecessor, returning late from the external call, is refused at the
  settlement's ownership CAS and writes nothing -- never a mirror; the
  winning version converges on the source and every mirrored seat.
- **The runner honours the durable window (92bae938, second pass).** A
  predecessor paused between its invocation fence returning and
  `execve` for LONGER than the window used to be able to resume and
  spawn anyway, after a successor had already reconciled the start as
  abandoned and triggered its own -- a second, uncaught rotation
  (`both_triggered == 2`). The owner now hands the trigger the absolute
  `deadline` its own `invocation_window_ends_at` promised (minus the
  margin: the instant by which the native call must have RETURNED), and
  checks the SAME clock itself immediately after the fence returns.
  `NativeRefreshTrigger.refresh(config_dir, *, deadline)` reads that
  clock again immediately before spawning: at or past `deadline` it
  raises `InvocationDeadlinePassed` -- nothing invoked, treated exactly
  like a lost claim, no settlement write, the successor's reconciliation
  decides the intent -- otherwise it runs bounded by `min(trigger
  timeout, deadline - now)` and kills the child on expiry
  (`ProbeTimedOut`, unchanged). The margin -- unchanged at 30s -- is
  what has to cover the hop to `execve` and the kill latency, so that no
  predecessor child can be alive once a successor's `now <
  invocation_window_ends_at` check flips. What the durable start plus
  this bound together guarantee is that no successor is authorized
  inside the window, that a late predecessor never spawns OR writes a
  mirror once its deadline has passed, that a spawned predecessor can
  never outlive its deadline, and that a start left behind is
  reconciled from the live source (landed -> mirrored without a
  trigger; absent -> typed abandoned start) rather than re-triggered.
- **The invocation is supervised INDEPENDENTLY of the owner (correction
  e522c4c1 packet 2, corrected by Sol correction 7d27115f packet 2 --
  see that section below for the full, current mechanics).** The
  relative-timeout bound above still leaves a gap: a pause between
  `_run_bounded`'s own deadline check and the actual OS spawn, or the
  owner process dying outright right after asking for the spawn, used
  to leave the promise unenforced. The production triggers compose
  `profiles.SupervisedJsonCommand` (never `SubprocessJsonCommand`,
  which every OTHER probe in the codebase still uses unchanged): its
  `run_json_until(command, env, *, deadline, source_config_dir=,
  expect_grant_version=, expect_account_fingerprint=)` (a) makes its OWN
  in-process check that `CLAUDE_CONFIG_DIR` (the snapshot) still carries
  its `.owner` fence marker (`SnapshotFenced` -- defense in depth; the
  AUTHORITATIVE check is now the supervisor's own, under its lock, per
  correction 7d27115f below); (b) writes a durable `launch.json` (this
  OWNER process's `pid`+`create_time`) BEFORE starting anything; (c)
  spawns the supervisor (run by FILE PATH, `NATIVE_SUPERVISOR_PATH` --
  never `-m`, so the scrubbed native environment needs no PYTHONPATH)
  with `start_new_session=True`, so the supervisor is its OWN
  session/process-group leader. That supervisor enforces the SAME
  absolute deadline (tightened by this object's own `timeout_seconds`)
  on its OWN clock regardless of what happens to the process that asked
  for it, writes its own durable identity record (`supervisor.json`) as
  its FIRST action, re-reads the LIVE source immediately before `Popen`
  (correction 7d27115f packet 1), spawns the native child WITHOUT a new
  session (sharing ITS OWN pgid, never the owner's), and writes a
  durable spawn record (`{pid, pgid, create_time, deadline, argv}`,
  `spawn.json` beside the snapshot) as soon as the child exists -- then
  kills ONLY the child at the deadline it was given (never its own
  process group, which the child shares). A child that finishes first
  has its output forwarded and the exit code passed through; a killed
  child (exit `124`) surfaces as `ProbeTimedOut`; a deadline already
  past BEFORE the supervisor could even spawn (exit `125`) surfaces as
  `InvocationDeadlinePassed` (identical handling to the in-process
  check, re-exported from `profiles` so both paths raise the SAME
  exception type); a live-identity mismatch (exit `126`) surfaces as
  `SourceDriftAtLaunch`; the supervisor's own marker re-check failing
  under its lock (exit `127`) surfaces as `SnapshotFenced` too.
- **A successor proves the predecessor effect cannot begin or land
  BEFORE deciding anything (packet 2(c)/(d), `_recover_predecessor_
  effect`, corrected by Sol correction 7d27115f -- see that section
  below).** Before settling or triggering, the successor takes the SAME
  exclusive lock the supervisor holds and reads ANY of the predecessor's
  durable records directly (`launch.json`/`supervisor.json`/
  `spawn.json` -- the files ARE the record; no cooperation from the
  predecessor is needed), killing whatever they name still alive
  (`profiles.recover_predecessor_launch`) before discarding the
  predecessor's snapshot outright. When NONE of the three exist for a
  pending, STARTED intent, that is fail-closed, never assumed harmless
  (correction 7d27115f packet 2(c)).
- A takeover is never refused forever: an unparseable deadline or
  window fails closed only until an operator repairs the journal,
  exactly like an unparseable lease.

## Canonical sources (slice D; critique F1/F7 of slice C)

- The `bound` row's `destination_kind` (`seat` when absent: every row
  written before slices A+B is seat-sourced) is carried on `_Seat`,
  every report shape and every journal payload; grants group by the
  source store `(kind, alias)` and are claimed under its config-dir
  fingerprint (correction 71a462c7 packet 4). The same alias text names
  DIFFERENT accounts in the two families, so the kind is never dropped.
- Source resolution is by kind: `seat` through `ProfileRegistry`,
  `canonical` through `AccountRegistry` (`CredentialRenewal(...,
  accounts=)`; `build_credential_renewal(..., accounts= | accounts_path=)`
  loads it with `AccountRegistry.load_optional(path, seats=registry)`
  exactly as `account_switch._default_factory` does -- the CLI tick
  passes `<repo_root>/config/accounts.yaml` -- and shares ONE registry
  with the composed `AccountSwitch`, so a canonical-sourced
  `refresh_mirror` resolves). A canonical-kind row whose alias is not
  enrolled is excluded `unknown_alias`; it never falls back to the seat
  directory of the colliding alias.
- A canonical source receives exactly ONE runtime write (INFRA-406;
  this bullet used to say "only ever read back", which the adoption
  below contradicted): the trigger runs on a private snapshot of the
  source's grant, and `_finish_trigger` adopts back the COMPLETE
  credential that same account's own native refresh produced -- refused
  `grant_refresh_failed` (cause `rotated_credential_incomplete`) when the
  rotated credential carries no refresh grant, and refused
  `source_identity_changed` (cause `changed_after_trigger`, snapshot
  discarded, zero writes) unless the LIVE source still holds exactly the
  grant that was copied (`_grant_version`, refresh grant included) and
  its login artifact still names the validated account UUID
  (`_live_source_identity_drift`, the same check that fences the
  invocation; before INFRA-406 this step compared the access version
  alone). Never another identity, never an access-only mirror. The
  module also asserts before every delegated write that the SEAT
  directory it hands to `refresh_mirror` is not classified canonical by
  the account registry (`canonical_store_protected` per seat, zero
  writes, `refresh_mirror` never called). `refresh_mirror`'s own
  `_assert_writable_seat_store` is the second, identical guard.
- A SEAT-kind source that a live cell runs on (`project_cells` in
  `active`/`handoff_required` for that alias) is never triggered: its
  own process refreshes natively and two refreshers on one grant is the
  rotation hazard. When the trigger would be needed the grant is skipped
  with the typed `source_seat_live` (journaled and released like every
  other grant refusal, zero store writes); once that process has renewed
  the source (fresh, beyond the lead) the mirrors refresh without any
  trigger.
- A manual native seat login landing between the claim and the mirror
  write is found by `refresh_mirror`'s live-store reconciliation
  (`_expect_seat_store`) and surfaces as the per-seat outcome
  `seat_store_changed_by_login`: recorded on the grant's `completed`
  row, zero writes to that seat (the login store is left exactly as
  found), the grant's other seats refresh, and the claim is released in
  the same completion. Such a seat holds a complete credential and is
  never selected again.

## Security

No token value is journaled, printed or placed in an exception. Payloads
carry 16-hex credential VERSION markers, account fingerprints, ISO expiry
timestamps, aliases, switch ids and fixed reason codes. The trigger's
free-form output is never journaled. Tests grep every `payload_json`
for the fake token literals.

## Verified behaviour (2026-09-19)

Correction 71a462c7 packet 5 was proven live against an authorized
canonical profile (`/Users/<operator>/Work/harness/artifacts/agent-orchestration/
infra388-v0-native-refresh-evidence.md`, observations 20:32-20:36 UTC,
corrected 20:35-20:36 UTC). The facts, plainly:

- **`claude auth status --json` is PASSIVE.** Under the correct
  environment (see below), it reports `loggedIn` from the store exactly
  as it stands -- it NEVER refreshes an expired access token from its
  refresh grant and NEVER rewrites the login artifact. Confirmed by
  control: the keychain item's `mdat`, `expiresAt`, the access token's
  digest and the login artifact's `mtime`/`profileFetchedAt` were all
  unchanged before and after the call, even though a valid refresh
  grant was present.
- **One bounded `claude -p` turn DOES refresh.** `claude -p "Reply with
  exactly RENEWAL_OK and nothing else." --model haiku --max-turns 1
  --output-format json --no-session-persistence` (~8s, under the same
  environment) rotated an EXPIRED access token: a new version, expiry
  advanced +8h, the refresh grant retained (unchanged
  `refreshTokenExpiresAt`), and the login artifact rewritten
  (`profileFetchedAt` advanced -- the turn re-fetched the server
  profile). This is the ONE demonstrated native trigger, so it is now
  the default (`refresh_trigger: prompt_turn`).
- **The environment rule.** Exec the real binary (`~/.local/bin/claude`,
  or PATH-resolved -- both acceptable) directly, NEVER through a login
  shell: the seat's shell defines a `claude` FUNCTION that rewrites
  `CLAUDE_CONFIG_DIR` by `$PWD`, silently probing/triggering the wrong
  store. The child environment is the daemon's OWN inherited
  environment with every `CLAUDE*` key removed (not just the specific
  provider-route keys: `CLAUDE_CONFIG_DIR` itself, `CLAUDECODE`,
  `CLAUDE_CODE_*`, `CLAUDE_PID`, `CLAUDE_EFFORT`, ...) plus the existing
  route-scrub keys, then exactly one `CLAUDE_CONFIG_DIR` set to the
  source directory -- **NEVER `env -i`**: under a fully emptied
  environment the Keychain is unreadable and the CLI reports
  not-logged-in even for a freshly-logged-in store (proven by a control
  run against a known-fresh profile).

Design consequence for INFRA-388: a SEAT stays renewable for free
through its own COMPLETE credential, refreshed by its own running
process (K1's rule 1 -- always preserve/restore the seat's own grant --
already guarantees this; this module never touches such a seat,
`source_seat_live`). An ACCESS-ONLY mirror sourced from an IDLE
canonical store has no running process to refresh it, so this module's
bounded `claude -p` turn on the canonical source is what keeps it
renewable -- and that costs one minimal-model turn per renewal, gated by
the existing lead/TTL rules (`lead_seconds`, the claim TTL, the
per-effect fence) exactly like every other effect this owner performs.

### Trigger selection (correction 71a462c7 packet 5)

`config/credential_renewal.yaml` -- `refresh_trigger: prompt_turn`
(**the default**, `ClaudePromptTurnRefreshTrigger`: one bounded `claude
-p "Reply with exactly RENEWAL_OK and nothing else." --model haiku
--max-turns 1 --output-format json --no-session-persistence` under the
source directory, the `provider-probe --fable-capacity` bounded-inference
idiom, reading only the structured `is_error`), `auth_status`
(`ClaudeAuthStatusRefreshTrigger` -- selectable, demonstrated PASSIVE,
see above), or `none` (`NoRefreshTrigger` -- never invokes anything;
recognized BEFORE any effect, so a grant that would need the trigger
refuses the typed `native_refresh_unavailable` with the claim released
and zero store writes, while a source that is already fresh still
re-mirrors normally). `build_credential_renewal(...,
refresh_trigger=|config_path=)` resolves the choice (an unknown value or
an unparseable file is a `ValueError`, never a silent fallback);
`load_refresh_trigger_choice` / `build_refresh_trigger` are the seams.
The two INVOKING triggers default to `profiles.SupervisedJsonCommand`
(correction e522c4c1 packet 2 -- its OS child is spawned by the
independent `native_supervisor` process, bounded by
`trigger_timeout_seconds`); the account-identity probe (`refresh_mirror`'s
own pre-write check) keeps composing a plain `SubprocessJsonCommand`,
since it never needs the durable-window guarantee a renewal trigger
does. A test (or an explicit `command=`) may still share ONE fake
`JsonCommand` between both for a from-scratch production-composition
proof; `none` never runs anything.

The trigger CONTRACT is demonstrated in the production composition
(`tests/test_credential_renewal.py`, `test_production_composition_*`):
`build_credential_renewal` over the real `AccountSwitch` (a switch driven
to `bound` through `execute`), with only the native process (one fake
`JsonCommand` runner that answers `auth status`, stamps the login
artifact and rotates the near-expiry credential -- new version AND later
expiry -- on the configured command family) and the keychain stood in
for. The real trigger class, the real re-read/compare, the real
passive login-artifact validation, the real one-turn proof and the real
`refresh_mirror` write path succeed
end to end for either invoking trigger (including with NO configuration
at all, proving the default); a native process that does not rotate
yields the typed `grant_refresh_failed` with zero mirror writes; `none`
yields the typed `native_refresh_unavailable` with zero mirror writes
and never touches the sentinel trigger's `.refresh` (it would raise if
called). Which native command rotates on a live account was the live
half of packet 5 (operator-owned, now closed by the 2026-09-19
evidence above): the composition proves the path, the live run proved
the native client's behaviour.

## Correction e522c4c1 (2 Critical, on top of 8955f9a)

Packet 1 closed the read-to-fence residual b1781394/92bae938 had
honestly documented but not closed: the native effect now runs on a
private, verified credential SNAPSHOT (`CredentialRenewal._create_snapshot`,
`_Snapshot`, `LoginArtifactCopier`/`FilesystemLoginArtifactCopier`) --
never the live source directory -- so a reassigned account can never be
acted on regardless of when a competing reauthentication lands; adoption
back into the live source is its own fenced compare-and-set
(`_finish_trigger`), journaling `trigger_effect_discarded` when it
refuses. Packet 2 made the invocation obey its durable window
independently of the owning process: the native child is spawned by a
new, separate module, `hermes_orchestrator.native_supervisor` (its own
process group, its own independent deadline, a durable `spawn.json`
record), composed as `profiles.SupervisedJsonCommand`; a successor
proves a predecessor's effect cannot begin or land
(`CredentialRenewal._recover_predecessor_effect`,
`profiles.kill_recorded_process_group`) before deciding anything of its
own. See "Trigger effect state" above for the full mechanics and
`tests/test_credential_renewal.py` (`test_canonical_source_
reauthenticated_after_validation_before_invocation`,
`test_inactive_seat_source_reauthenticated_after_snapshot_creation`,
`test_production_canonical_source_reauthenticated_after_validation`,
`test_two_owner_production_trigger_paused_before_os_child_never_overlaps`)
and `tests/test_profiles.py`
(`test_native_supervisor_kills_orphaned_child_at_deadline_after_owner_dies`,
a real three-process crash reproduction) for the required proofs.

Residual, honestly stated: the ephemeral vault entry a snapshot's own
credential occupies (`renewal-snapshot-<intent_event_id>` under
whatever `CredentialStorePort` composes -- a macOS Keychain item in
production) has no generic "delete a live item at this path" capability
in that port, so a settled snapshot's vault entry is left inert
(unreadable again, since no code ever re-derives that exact snapshot
path) rather than actively removed; the snapshot's real DIRECTORY is
always removed. This is a vault-hygiene leak, not a correctness or
identity gap -- it does not affect this correction's guarantees.

## Correction 7d27115f (2 Critical, on top of e522c4c1)

Packet 1 closed the LAST gap correction e522c4c1 left honestly
documented: a reassignment of the LIVE source landing after the
owner's `_create_snapshot` copy and before the native process actually
starts could still be rotated -- the stale snapshot carries the
ORIGINAL account's grant, and the provider-side refresh that turn
causes is real and irreversible regardless of what the adoption CAS
later refuses to write back. The live-source identity check now moves
INTO the process that actually starts the native call:

- **In-process backstop, every composition
  (`CredentialRenewal._live_source_identity_drift`).** Immediately
  before `_invoke_trigger` calls the trigger's `refresh`, the owner
  re-reads the LIVE source (never the snapshot) fresh -- the store's
  `_grant_version` and the login artifact's `_identity_fingerprint` --
  and compares both with what the (already-journaled) `trigger_started`
  intent expects. Any drift settles that start `trigger_abandoned`
  (cause `source_drift_before_trigger`, origin `credential` or
  `login_artifact`) and refuses the typed `source_identity_changed` --
  zero native calls, the live source untouched, the snapshot discarded.
  This is the ONLY check a trigger composing a plain `JsonCommand`
  (every unit-test fake, and `SubprocessJsonCommand`) ever gets, and it
  is sufficient for it: such a trigger never spawns a detached OS
  process, so there is no wider window to close.
- **Supervisor-level fence, the production path
  (`native_supervisor.live_source_identity`,
  `profiles.SupervisedJsonCommand.run_json_until`).** The production
  trigger hands the supervisor `--source-config-dir <live source>`,
  `--expect-grant-version <digest>` and `--expect-account <fingerprint>`
  -- the same two pure digests (`_grant_version`, artifact
  `_identity_fingerprint`) factored into `native_supervisor.py` itself
  as stdlib-only functions (`grant_version`, `identity_fingerprint`,
  `read_live_credential` -- the SAME `security find-generic-password`
  idiom `KeychainCredentialStore.read` uses -- and
  `read_live_login_account_uuid`), so the supervisor needs no package
  import at all. Immediately before `Popen`, the supervisor re-reads the
  LIVE source ONE MORE TIME, on its own clock, in its own process: a
  mismatch is `EXIT_SOURCE_DRIFT` (126) -- nothing spawned -- which
  `SupervisedJsonCommand` raises as the typed `profiles.
  SourceDriftAtLaunch`, mapped by `CredentialRenewal` to the SAME
  `source_identity_changed`/`source_drift_before_trigger` refusal the
  in-process check produces. This closes the gap the in-process check
  cannot: a scheduler pause, or this owning process dying outright,
  between its own check and the actual OS spawn.

Packet 2 made launch and recovery fail closed across BOTH remaining
gaps in the launcher itself:

- **The `.owner` marker check -> supervisor start gap.**
  `SupervisedJsonCommand.run_json_until` still makes its own in-process
  marker check (defense in depth) and now ALSO writes a durable
  `launch.json` (`{pid, create_time, intent_id, deadline}` of the OWNER
  process) beside the snapshot BEFORE calling `subprocess.run` to start
  the supervisor -- with `start_new_session=True`, so the supervisor is
  its own session/process-group leader. The supervisor's OWN first
  action (before ANY check) is writing `supervisor.json` (`{pid, pgid,
  create_time}`); it then takes an exclusive `fcntl.flock` on
  `.owner.lock` and, UNDER THAT LOCK, re-checks the marker itself. A
  successor's `profiles.recover_predecessor_launch` takes the SAME lock
  (bounded non-blocking polling, then a blocking acquire as a last
  resort -- it must never proceed unsynchronized with a genuinely
  mid-check supervisor) BEFORE it ever removes the marker: a predecessor
  paused after its OWN in-process check either finds the successor
  already holds the lock (waits, then is killed by the recorded pgid)
  or -- once it does acquire the lock itself -- finds the marker already
  gone and refuses (`EXIT_SNAPSHOT_FENCED`, 127, surfaced as
  `SnapshotFenced`, identical to the pre-existing in-process case).
- **The Popen -> spawn.json gap.** The native child is now spawned
  WITHOUT `start_new_session` -- it inherits the supervisor's own
  process group -- so a successor's `killpg` of the pgid recorded in
  `supervisor.json` (written before ANY check, let alone the spawn)
  reaches a child that exists before its OWN `spawn.json` record does.
  `recover_predecessor_launch` attempts this `killpg` UNCONDITIONALLY
  once a `supervisor.json` record exists (never gated on the
  supervisor's own pid still being alive -- the supervisor may already
  be dead while an orphaned child it spawned lives on, sharing its
  pgid): a residual, honestly accepted pid/pgid-reuse risk, exactly the
  same class the pre-existing `kill_recorded_process_group` already
  carries for its own child-recorded case. The supervisor's OWN internal
  deadline-kill, by contrast, kills ONLY the child process directly
  (`process.kill()`, never `killpg` of its own group) -- a self-`killpg`
  there would `SIGKILL` the supervisor mid-function, before it could
  report anything at all.
- **Fail-closed launch evidence, never "no record means no effect."**
  `CredentialRenewal._recover_predecessor_effect` now treats ANY of
  `launch.json`/`supervisor.json`/`spawn.json` existing as evidence a
  predecessor reached the launcher (kill whatever is still alive by it,
  then discard the snapshot). When NONE exist for a pending, STARTED
  intent, that is honestly ambiguous -- the predecessor may simply be
  paused between its `trigger_started` DB commit and `run_json_until`'s
  own first write -- so the successor does NOT proceed: it falls back to
  the journaled `trigger_started` row's own `owner` (pid/host/session,
  the only evidence left) and refuses `predecessor_launch_unproven`
  (claim released, intent left unsettled for the NEXT successor to
  re-check) unless that pid is on THIS host and verifiably dead
  (`os.kill(pid, 0)` raising `ProcessLookupError`). A pid on another
  host, or one still alive on this host, fails closed permanently until
  an operator repairs the journal -- exactly like an unparseable
  deadline elsewhere in this module. This fallback is gated on
  `launch_evidence_expected` (journaled on `trigger_started`,
  `True` only when the trigger composes something exposing
  `run_json_until`): a plain `JsonCommand`/`SubprocessJsonCommand`
  composition never launches a detached OS process at all, so "no
  launch evidence" for one of those is exactly "nothing was spawned," as
  it always was.

Typed exit codes (`native_supervisor.py`, all distinct from the
pre-existing `EXIT_DEADLINE_PASSED` (124) and `EXIT_NEVER_SPAWNED`
(125)): `EXIT_SOURCE_DRIFT` (126, packet 1 -> `profiles.
SourceDriftAtLaunch`) and `EXIT_SNAPSHOT_FENCED` (127, packet 2(b) ->
`profiles.SnapshotFenced`). New typed grant outcome:
`credential_renewal.PREDECESSOR_LAUNCH_UNPROVEN` (packet 2(c)).

Residual, honestly stated: the interval between the supervisor's live
identity check (immediately before `Popen`) and the native child's
first HTTP request to the provider is NOT independently bounded here --
it is whatever the OS takes to complete `execve` and the client's own
startup, typically low milliseconds. A reassignment landing in THAT
exact sliver is not (and cannot be, short of the provider itself
fencing on a request-scoped identity token) caught by this correction;
what packet 1 guarantees is that no check-then-act gap wider than that
irreducible sliver exists any more between the owner's validated intent
and the OS spawn. The `killpg`-by-recorded-pgid fallback in
`recover_predecessor_launch` (packet 2(c), above) also carries a
bounded, honestly-accepted pid/pgid-reuse risk when killing an
UNRECORDED orphan whose only evidence is a dead supervisor's own
`supervisor.json` -- the same class of residual the original
`kill_recorded_process_group` already accepted for its own case.

Required proofs: `tests/test_credential_renewal.py`
(`test_production_canonical_source_reauthenticated_after_validation`,
`test_inactive_seat_source_reauthenticated_after_snapshot_creation` --
both now zero-native-call, in-process-fenced reproductions; the "during
an already-started invocation" backstop for `changed_after_trigger`
remains `test_production_post_refresh_identity_mismatch_writes_no_mirror`
and the adoption-CAS tests above;
`test_two_owner_production_trigger_paused_before_os_child_never_overlaps`
-- now a REAL `SupervisedJsonCommand`/`native_supervisor` two-owner
reproduction, paused via a test-only `subprocess.run` interposition at
the exact "after the owner-marker check, before the supervisor starts"
seam, proving the predecessor's fake native argv is NEVER spawned, by a
sentinel file's continued absence) and `tests/test_profiles.py`
(`test_supervised_json_command_source_drift_at_launch_refuses_before_popen`,
`test_supervised_json_command_matching_live_identity_spawns_normally`,
`test_native_supervisor_own_marker_recheck_refuses_under_its_lock`,
`test_recover_predecessor_launch_kills_supervisor_pgid_before_spawn_record`
-- a real three-process reproduction of the spawn-before-record gap,
`test_recover_predecessor_launch_reports_no_evidence_when_snapshot_is_untouched`).

## Correction 7d27115f, post-submission fix (2 Critical, on top of 3959cf0)

A pre-submission critique of 3959cf0 found two Critical defects in the
recovery seam packet 2(c)/(d) added above.

- **CRITICAL 1 -- the owner-fence marker is now removed WHILE STILL
  HOLDING `.owner.lock`, never after.** Previously
  `profiles.recover_predecessor_launch` released the lock in its
  `finally` and returned; `SNAPSHOT_OWNER_FILE` (the `.owner` marker)
  was only ever removed LATER, by `CredentialRenewal.
  _discard_snapshot_dir`'s lock-free `shutil.rmtree`, called from
  `_recover_predecessor_effect` well AFTER the lock had already been
  released. A predecessor supervisor blocked in its OWN
  `_acquire_lock` (`native_supervisor.py`) is released the INSTANT the
  successor drops the lock and can re-check the marker (the check right
  after `_wait_for_sentinel(pause_before_check)`) BEFORE the later,
  lock-free `rmtree` ever runs -- it would find the marker still there
  and spawn. `recover_predecessor_launch` now unlinks
  `SNAPSHOT_OWNER_FILE` itself, unconditionally, in the SAME locked
  section as its kill pass, immediately before `finally` releases the
  lock -- by the time any other holder can observe the lock becoming
  free, the marker is already gone. (The rest of the snapshot directory
  may still be discarded later, outside the lock, exactly as before --
  only the fence marker's removal had to move.) Required test:
  `test_recover_predecessor_launch_removes_marker_under_the_lock_before_resume`
  (`tests/test_profiles.py`) -- a REAL `native_supervisor` process
  paused (test-only `--pause-before-lock`) before it has written
  anything at all; the successor's full recovery pass (lock, kill pass,
  marker removal, lock release) runs to completion while it is held
  there; only then is it released, and it refuses
  (`EXIT_SNAPSHOT_FENCED`) under its own re-check -- a sentinel file's
  continued absence proves its native argv was never run.

- **CRITICAL 2 -- never an unbounded wait, and the whole recovery now
  runs off the event loop.** `recover_predecessor_launch` polled
  `LOCK_NB` for `wait_seconds` (5 s) and then fell back to a PLAIN
  BLOCKING `fcntl.flock(LOCK_EX)` with no timeout: a stuck-but-alive
  predecessor holding the lock deadlocked the successor forever (the
  kill logic only ran AFTER acquisition, so a stuck holder was never
  even killed). Worse, the call chain
  (`_reconcile_pending_trigger` -> `_recover_predecessor_effect` ->
  `recover_predecessor_launch`) was a plain blocking `def` called
  directly from the async tick's `_renew_grant`, with no
  `asyncio.to_thread` -- an unbounded wait there would have frozen the
  daemon's entire event loop, not merely this owner's own turn. The
  bounded strategy now is: poll `LOCK_NB` for `wait_seconds`; if that
  expires, read `supervisor.json` (unsynchronized) and, when present,
  `killpg` its recorded pgid (verified by pid+`create_time` when that
  pid is still alive -- `_killpg_verified_supervisor`, also the MINOR
  fix below; unconditional only when it is not) -- a live holder dies,
  releasing its own `flock` as a kernel side effect of exiting; then
  retry the `LOCK_NB` poll for one more short window
  (`retry_wait_seconds`). If STILL held, this raises the typed
  `profiles.PredecessorLockHeld` -- never waits further.
  `_recover_predecessor_effect` catches it and raises
  `_GrantRefused(credential_renewal.PREDECESSOR_LOCK_HELD)` -- the SAME
  fail-closed treatment as `PREDECESSOR_LAUNCH_UNPROVEN` (grant skipped
  this tick, claim released, intent left for the next successor).
  `_reconcile_pending_trigger` is now `async def` and hands
  `_recover_predecessor_effect` to `await asyncio.to_thread(...)` --
  the same seam every other blocking call in this module already uses.
  Required tests (`tests/test_profiles.py`):
  `test_recover_predecessor_launch_kills_stuck_holder_named_by_record_within_bound`
  (a helper process holds `.owner.lock` and never dies voluntarily, but
  a real `supervisor.json` names it -- killed by verified pgid, lock
  acquired, well within `wait_seconds + retry_wait_seconds` plus
  margin) and
  `test_recover_predecessor_launch_raises_predecessor_lock_held_when_unnamed`
  (the same stuck holder, but NO record names it -- nothing to kill,
  `PredecessorLockHeld` raised within the same bound, the holder never
  touched). `tests/test_credential_renewal.py`:
  `test_predecessor_lock_held_maps_to_fail_closed_refusal` (the typed
  refusal mapping) and
  `test_reconcile_pending_trigger_recovery_runs_off_the_event_loop` (a
  fake blocking recovery -- a REAL `time.sleep` at the `asyncio.
  to_thread` seam -- proven not to block a concurrent coroutine ticking
  on `asyncio.sleep`).

- **MINOR -- `killpg` verified before signalling, like the pre-existing
  case.** `recover_predecessor_launch`'s `os.killpg(supervisor.pgid)`
  had no `create_time` pre-check, unlike `kill_recorded_process_group`.
  `_killpg_verified_supervisor` now checks `_process_matches_record`
  when the supervisor's recorded pid is CURRENTLY alive (never `killpg`
  a pid the OS has since reused for an unrelated process); when it is
  dead, the documented unconditional pgid fallback still applies (an
  orphaned child spawned without `start_new_session` can outlive a dead
  supervisor while sharing its pgid, with no record of its own at all
  -- there is no live pid left to verify a match against in that case).
  This function is now called TWICE in sequence for the same record in
  the worst case (once, unsynchronized, to dislodge a stuck lock
  holder; once more, under the lock, as part of the normal kill pass),
  so by the second call the process may already be reaped and its pid
  already reused by something this caller has no permission to signal
  -- `PermissionError` is suppressed alongside `ProcessLookupError` for
  exactly that reason, the same honest, bounded pid/pgid-reuse residual
  `kill_recorded_process_group` already accepted for its own case
  (never a reason to let a best-effort kill pass raise); the
  `spawn.json`-recorded kill immediately below it accepts the same
  residual, for the same reason (it may name a child sharing a pgid
  this function's own supervisor kill just reaped).

- **Stale cross-reference corrected.** `native_supervisor.py` and this
  document both named `account_switch.KeychainCredentialStore`; the
  real class is `account_switch.SecurityCommandCredentialStore`.
  Corrected in both places -- no behavioural change, since
  `native_supervisor.py` never imports the package at all (the
  reference was doc-only, in a docstring naming the class it mirrors).

## Correction c7fe139d (2 Critical, on top of 47d580d)

A review of 47d580d found the identity fence still enforced only at the
LAUNCHER's own final read, never at the operation that actually STARTS
the native effect, and the deadline/evidence machinery still had three
reproducible gaps in the Popen-to-record interval and in how malformed
(as opposed to absent) durable evidence was treated.

### Packet 1 -- a durable invocation fence on every identity writer

**The defect.** `native_supervisor.py`'s final check compared only the
credential grant version and the login-account fingerprint; it never
revalidated the intent's alias-binding sequence or the source
config-directory fingerprint. Sol's own reproduction appended a new
`account_alias.bound` row (through `account_switch._journal_alias_binding`
-- a bind, `verify_alias`, or a manual-login-supersede landing) after the
renewal's last fresh read but before its native invocation, on a SECOND,
independent connection; the renewal reported `trigger_invoked=true`
anyway, with one native call, one source write, and two mirror writes.

**The fix -- a new table, `credential_invocation_fences`** (migration
`0127_credential_invocation_fences.sql`, renumbered past INFRA-385's own
0125 and INFRA-386's own 0126; both are real migrations on their own
branches, and the runner tolerates the resulting gap, applying every
migration file whose version is not yet recorded, never only
`version > max`):

```
CREATE TABLE credential_invocation_fences (
    fence_id TEXT PRIMARY KEY,
    aggregate_id TEXT NOT NULL,
    intent_event_id TEXT NOT NULL,
    alias_kind TEXT NOT NULL,
    alias TEXT NOT NULL,
    source_config_dir_fingerprint TEXT NOT NULL,
    binding_sequence INTEGER,
    expected_grant_version TEXT,
    expected_account_fingerprint TEXT,
    claim_token TEXT NOT NULL,
    started_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'active'
);
```

with a partial `UNIQUE` index on `(alias_kind, alias) WHERE state =
'active'` (kind is part of the key -- INFRA-349's edge-identity defect
already taught this codebase that the same alias text can name
different accounts in the `seat`/`canonical` families) and a partial
index on `source_config_dir_fingerprint WHERE state = 'active'` for the
config-directory match.

`CredentialRenewal._fence_invocation` inserts exactly one `active` row
in the SAME `BEGIN IMMEDIATE` that journals `trigger_started` -- they
commit or roll back together, so a reader can never observe the durable
start without the fence protecting it, or the fence without the start
it protects. `expires_at` is copied from the SAME
`invocation_window_ends_at` the intent journals, so the fence lapses
exactly when the invocation's own durable window does; every reader
compares `expires_at > now`, so an expired row (a crashed owner's
unreleased fence) never blocks. `CredentialRenewal._release_invocation_fence`
marks it `released` in the SAME transaction that journals
`trigger_landed`/`trigger_abandoned` -- called from both
`_settle_trigger_intent` (the owner settling its own intent) and
`_reconcile_pending_trigger` (a successor settling a predecessor's
leftover start, landed or abandoned).

**Every OTHER Hermes-side writer that can reassign the alias binding, the
grant version, the account fingerprint, or the config-directory identity
a fenced invocation was validated against** now checks, on its OWN
connection inside its OWN `BEGIN IMMEDIATE`, immediately before its own
write, that no active unexpired fence covers the alias or the
configuration directory it is about to touch
(`account_switch._refuse_if_invocation_fenced`):

- `account_switch._journal_alias_binding` -- THE one `account_alias.
  bound` writer (bind, `verify_alias`, and the manual-login-supersede
  path all funnel through it) -- the exact writer Sol's own
  reproduction used;
- `AccountSwitch._assert_writable_seat_store` -- THE one predicate
  every credential-store WRITE (adoption's and mirror refresh's
  `write_access_only`, a rollback's `restore_preserved`, and both of
  `_preserve_seat_credential`'s `preserve` call sites) passes
  immediately before its mutating call. Every mutating call site holds
  its `connection`'s transaction open across its own mutating call so
  the check and the write it guards share one SQLite connection under
  one `BEGIN IMMEDIATE`, without exception -- see "Correction: closing
  the `preserve` call sites' fence gap" below for the round that closed
  the last exception (the two `preserve` call sites briefly ran this
  check in a separate, already-committed transaction).

Because the check and the write share one connection under one `BEGIN
IMMEDIATE`, and the fence's own writer commits under that SAME
single-writer serialization, a reassignment can never land between a
reader's check and its write -- SQLite's own lock makes the fence
atomic, not application-level timing. Both writers refuse the typed,
zero-write `renewal_in_progress`, never appending any event on that
connection.

Required tests: `tests/test_account_switch.py`
`test_journal_alias_binding_refuses_when_invocation_fence_active`,
`test_journal_alias_binding_refuses_when_fence_covers_config_dir_only`,
`test_journal_alias_binding_proceeds_once_fence_expired`,
`test_assert_writable_seat_store_refuses_when_invocation_fence_active`,
`test_assert_writable_seat_store_proceeds_once_fence_expired`;
`tests/test_credential_renewal.py`
`test_production_canonical_alias_rebind_during_active_fence_is_refused`
and `test_production_inactive_seat_alias_rebind_during_active_fence_is_refused`
-- Sol's own reproduction, closed end to end through a real, second,
independently connected production `AccountSwitch`: the rebind is
refused with zero writes and the owner's own renewal completes normally
with exactly one rotation and one mirror write.

### Correction: closing the `preserve` call sites' fence gap

**The defect (an independent reviewer's own deferred observation on
the candidate that shipped packet 1 above).** The two `preserve` call
sites in `_preserve_seat_credential` -- the rule-1 backup of a seat's
own current credential (around the seat-store branch) and the rule-3
backup of the profile-mirrored source's (around the `profile:<alias>`
branch) -- ran `_assert_writable_seat_store(..., connection)` inside a
SHORT `with self._database.transaction()` that COMMITTED before
`preserve()` executed. The invocation-fence check and the external
credential-store write it guards did not share one `BEGIN IMMEDIATE`,
narrower than the atomicity every other fenced writer already got: a
renewal could insert its fence in the window between the switch's
check and its `preserve` call.

**The fix -- option A, matching the Harness's own established
pattern.** `refresh_mirror`'s own `write_access_only` call already
holds `self._database.transaction()` open across its mutating,
budget-bounded await (check, then write, then commit, all inside one
`BEGIN IMMEDIATE`); the two `preserve` call sites were the only
mutating credential-store writers that did not follow that same shape.
Both now do: the check and the `preserve` call run inside the SAME
transaction, which commits only after `preserve` returns. This is safe
under the two conditions the codebase's own contract requires of
holding a write lock across an `await`:

- **`preserve` is bounded.** It runs through `_mutate_under_budget`,
  the switch's own shared `Deadline` -- exactly the same boundedness
  `write_access_only` and `restore_preserved` already have under the
  established pattern. A production `SecurityCommandCredentialStore`
  call that outlives the deadline is a DEFINITIVE terminal result (its
  subprocess is cancelled and awaited); a synchronous test double that
  outlives it raises `_CredentialWriteOutcomeUnknown`, handled by
  `_refuse_unknown_write` OUTSIDE the transaction (see below).
- **`preserve` never re-enters this connection.** The production
  `SecurityCommandCredentialStore.preserve` shells out to the macOS
  `security` CLI; it never touches `self._database`. Holding the
  transaction's `BEGIN IMMEDIATE` open across it blocks only OTHER
  connections' own write transactions (real SQLite file-level
  serialization across the daemon's and the `credential-renewal`/
  `response-watchdog` CLI subcommands' independently opened
  connections) -- never a same-connection nested `BEGIN IMMEDIATE`,
  which SQLite refuses outright. `_refuse_unknown_write` (the only
  exception-path caller that itself opens a fresh transaction) is
  invoked from OUTSIDE the `with` block -- the `try`/`except` wraps the
  whole transaction rather than nesting inside it -- so it never
  attempts to open a second transaction on a connection that still has
  one open.

Crash recovery needs no new bookkeeping: the check and the write share
the one open transaction, so a crash anywhere in that section
(including inside `preserve`) simply never commits it. SQLite discards
an uncommitted `BEGIN IMMEDIATE` when its connection closes, exactly
like any other aborted write -- there is no separate durable marker to
leak or clean up, and the next caller's own check-then-write proceeds
against the last durably committed state.

Required tests: `tests/test_credential_renewal.py`
`test_preserve_seat_credential_rule3_serializes_against_a_concurrent_renewal_fence`
-- a real `Database`, two real connections/threads, and the production
entry points `AccountSwitch.execute` (rule 3's second, concurrently-
driven switch) and `CredentialRenewal.tick`: a credential-store fake
blocks inside `preserve` until released while the renewal's own `tick`
-- called only once the switch is confirmed mid-`preserve` -- attempts
the SAME `(seat, max-b)` fence insertion; its own `BEGIN IMMEDIATE` is
proven genuinely stuck on SQLite's write lock (real elapsed time, never
a merely lucky ordering) until the switch's transaction commits, never
observed interleaved, and the vault entry `preserve` captures is
exactly `max-b`'s live credential from before either side ran, never
contaminated by the renewal's own concurrently-driven rotation of that
same store. `tests/test_account_switch.py`
`test_preserve_check_and_write_crash_recovery_converges_without_a_stuck_lock`
-- a process abandoned strictly between the fence check and `preserve`
(its connection simply closes, uncommitted, never rolled back) leaves
no stuck marker or held lock: a fresh connection's own check-then-
`preserve` proceeds immediately, with a short `busy_timeout_ms` so a
regression here fails fast rather than hanging. The four existing
`preserve` fence tests
(`test_preserve_seat_credential_rule_1_refuses_when_invocation_fence_active`,
`test_preserve_seat_credential_rule_1_proceeds_once_fence_expired`,
`test_preserve_seat_credential_rule_3_refuses_when_invocation_fence_active`,
`test_preserve_seat_credential_rule_3_proceeds_once_fence_expired`) stay
green unchanged -- covering rule 1's own shape of this same closed gap
statically.

### Packet 1(B) -- go-gated launch: nothing native executes before the final check

**The defect.** Even the two facts the launcher DID check were read
before `subprocess.Popen`: a focused reproduction mutated the live
login identity immediately after `live_source_identity` returned and
before `Popen`, and the native child still ran.

**The fix.** `native_supervisor.run` no longer spawns the native
command directly. It spawns a stdlib-only TRAMPOLINE (this same file,
`--trampoline` mode / `trampoline_run`) with `start_new_session=True`
-- its own session and process group, independent of both the
supervisor's pgid and the eventual native child's -- and hands it the
read end of a pipe via `pass_fds`. The trampoline blocks reading ONE
byte from that pipe before it ever spawns `argv`.

Sequence, in order: `supervisor.json` (plus the supervisor's own pgid
as the plain-text content of `.owner.lock`, packet 2(iii)) is written;
the owner-fence marker and deadline are re-checked; the trampoline is
`Popen`'d; an initial `spawn.json` is written naming the TRAMPOLINE
itself (`pid == pgid == session id`); ONLY THEN does the supervisor
perform the final live check of the file-level facts -- credential
grant version, login-artifact account fingerprint, and (new in this
correction) the source directory's OWN physical identity
(`directory_identity_fingerprint`: realpath + `(st_dev, st_ino)`,
catching a symlink retarget or inode swap that coincidentally preserves
the other two digests). Any drift: the trampoline is `killpg`'d (its
own pgid, never the supervisor's) before it ever reads the go byte --
nothing native ever executes -- and the supervisor returns
`EXIT_SOURCE_DRIFT`. No drift: the go byte is written; the trampoline
spawns the real child in ITS OWN new process group and overwrites
`spawn.json` with the child's own identity.

The residual: since durable evidence (`supervisor.json`, the initial
`spawn.json`, the lock-file pgid) is written strictly BEFORE the final
check and the go decision, the only interval this design cannot close
is the go-byte-to-execve gap inside the trampoline itself (`os.read` of
the go byte to `subprocess.Popen`) -- an unavoidable, non-durable,
single-process-scheduling gap with no identity decision left to make in
it, accepted as the honest bound.

Required tests: `tests/test_profiles.py`
`test_supervised_json_command_source_drift_at_launch_refuses_before_popen`
(a real `SupervisedJsonCommand`/`native_supervisor` process, paused via
`pause_before_check` before the owner-fence marker re-check -- with
nothing else pausable between there and the final identity check, a
mutation landed during this same pause is still caught by it; the
trampoline is durably recorded, then confirmed killed before it can
ever read its go byte) and
`test_supervised_json_command_matching_live_identity_spawns_normally`
(the undrifted half).

### Packet 2(i) -- the whole process tree is killed at the deadline, independently of the supervisor

**The defect.** The supervisor's own deadline path called
`process.kill()` (later `_kill_child_only`) on the direct child only,
never `killpg`; a native child that spawned its own descendant left
that descendant alive and able to land its effect after the deadline.

**The fix.** `trampoline_run` -- not the supervisor -- enforces the
absolute deadline against the real child, in the child's OWN process
group (`start_new_session=True` again, inside the trampoline): on
`communicate(timeout=...)` expiry it calls `os.killpg` of the child's
own pgid, reaching the whole tree the child may have spawned, and never
touching the trampoline's or the supervisor's own group. The
supervisor's own wait on the trampoline is a backstop only, bounded by
the same deadline plus a small grace margin, and its own timeout path
is likewise a `killpg` of the TRAMPOLINE's pgid (`_killpg_safe`), never
`process.kill()`.

**Known limitation (correction c7fe139d packet 2).** "Reaching the
whole tree" holds for every descendant that stays in the child's
process group/session; a descendant that calls its own `setsid()` or
double-forks into a new session escapes `killpg` and is not reached by
it. The native CLI this trampoline spawns does not daemonize, so this
is not expected in practice -- but the design does not rely on the
kill alone to keep such a descendant's result out: the absolute
deadline, the invocation fence, and the adoption CAS reject a late
effect regardless of whether the process that produced it was actually
killed.

Required tests: `tests/test_profiles.py`
`test_native_supervisor_deadline_kills_the_whole_descendant_tree` and
`test_deadline_expiry_kills_the_whole_descendant_tree_via_the_trampoline`
-- a real native child spawns a real grandchild that writes a sentinel
3s after starting; a 1.5-2s deadline expires first; the sentinel never
appears.

### Packet 2(ii) -- the Popen-to-record interval permits no effect

**The defect.** A pause/death between the trampoline's `Popen` and its
own durable spawn record left a window where a successor had nothing
to read, and a paused-then-dead owner left the trampoline itself
unbounded.

**The fix.** The trampoline's own go-wait is bounded by the SAME
absolute deadline the supervisor was handed, entirely independent of
the supervisor's own progress: an owning process (and everything it
started) dying between the trampoline's `Popen` and the supervisor's
`spawn.json`/go decision still leaves the trampoline to time out on its
own clock and exit without ever spawning the real command.

Required test: `tests/test_profiles.py`
`test_owner_killed_while_supervisor_paused_before_spawn_record_leaves_no_effect`
-- a real three-process scenario (owner, supervisor, trampoline); the
owner is killed while the supervisor is paused (`pause_after_spawn`)
after the trampoline exists but before any durable record names it;
the shared deadline passes with no go byte ever sent; no sentinel the
real command would create ever lands.

### Packet 2(iii) -- malformed evidence is a distinct, typed, fail-closed state

**The defect.** `read_launch_record`/`read_supervisor_record`/
`read_spawn_record` collapsed a file that EXISTS but fails to parse
into the same `None` an ABSENT file returns. A reproduction created a
live orphan with all three records unparseable; the dead-owner fallback
authorized progress while the orphan remained alive and later landed
its effect -- missing and malformed evidence were being treated as the
same case, when only missing evidence is honestly ambiguous about
whether a predecessor ever reached the launcher.

**The fix.**

- Each `read_*_record` function now raises `profiles.EvidenceMalformed`
  (naming the exact path) when the file exists but its JSON does not
  parse or validate; `None` is reserved for genuine absence.
- `native_supervisor._write_lock_pgid` writes the supervisor's own pgid
  as the plain-text (never JSON) content of `.owner.lock`, under the
  lock, before the go decision -- a third, independent source of
  killable evidence. `profiles.read_lock_file_pgid` reads it back;
  absence there is never itself a fourth "malformed" state, only one
  fewer thing to try.
- `recover_predecessor_launch` collects every malformed path
  (`on_malformed_evidence`, an optional caller callback) instead of
  silently treating each as absent. When any record is malformed, it
  kills everything it CAN still parse -- the other valid records, plus
  the lock file's own pgid via `os.killpg` -- and waits out the same
  bounded window used for the ordinary path. If nothing was
  parseable at all, or something parseable is still alive once the
  window closes, it raises `profiles.PredecessorEvidenceMalformed`
  (never removing the owner-fence marker); if everything named by
  parseable evidence converges dead within the window, it proceeds
  exactly like the ordinary path (marker removed, `found=True`).
- `CredentialRenewal._recover_predecessor_effect` maps
  `PredecessorEvidenceMalformed` to a typed, fail-closed
  `_GrantRefused(PREDECESSOR_EVIDENCE_MALFORMED)` -- the grant is
  skipped this tick, the claim released, the intent left for the next
  successor -- and journals a best-effort, never-gating diagnostic
  (`credential_renewal.predecessor_evidence_malformed_diagnosed`,
  via `_journal_malformed_predecessor_evidence`) naming exactly which
  record(s) were malformed, whether or not recovery went on to
  converge.

Required tests: `tests/test_profiles.py`
`test_read_spawn_record_raises_evidence_malformed_on_truncated_json`,
`test_malformed_launch_evidence_with_live_orphan_fails_closed_then_converges`
(a real live orphan process, a truncated `supervisor.json`, a valid
lock-file pgid -- the orphan is killed and recovery converges in the
SAME call), and
`test_malformed_launch_evidence_with_nothing_parseable_stays_refused`
(nothing parseable anywhere -- stays refused, marker retained);
`tests/test_credential_renewal.py`
`test_predecessor_evidence_malformed_maps_to_fail_closed_and_diagnosed`.

### Correction 0f0fd0fc (1 Critical, 1 Important, on top of c7fe139d)

Reviewer correction on `03b230d`: packet 2(i)'s own "the whole process
tree is killed at the deadline, independently of the supervisor" claim
still had a residual gap at the supervisor/trampoline seam itself, and
two schema-version assertions had not caught up with `0127`.

#### Packet 1 (Critical) -- the supervisor's backstop reaches the
trampoline's OWN descendant, never merely the trampoline's own group

**The defect.** `trampoline_run` spawns the native child (or, after this
correction, the exec-gate stage that becomes it) with
`start_new_session=True`, so it leads its OWN session/pgid, distinct
from the TRAMPOLINE's. The supervisor's only post-go enforcement, on its
own `communicate(timeout=...)` expiry, called `_killpg_safe(trampoline
.pid)` -- the TRAMPOLINE's pgid, which never contains that descendant.
So when the trampoline itself stalled (a `SIGSTOP` landing directly on
it, not merely on a child it spawned) right after it had spawned and
durably recorded the real child, the child ran straight past the
absolute deadline and landed its effect, while the supervisor still
returned `EXIT_DEADLINE_PASSED` (`124`) -- claiming a kill that never
happened. `run()`'s own docstring claimed `killpg(trampoline.pid)`
"reaches it and anything it may have spawned"; false by construction,
for exactly the reason packet 2(i) itself spawns that descendant into a
separate group on purpose.

**The fix -- defense in depth.**

- **(a) Durable identity BEFORE the real command can ever run.**
  `trampoline_run` no longer `Popen`'s the real command directly. It
  spawns a second, tiny stdlib GATE stage (this same file, `--exec-gate`
  mode / `gate_run`), in its OWN new process group, blocked reading its
  OWN go byte from a second pipe. The trampoline writes the durable
  spawn record naming the gate's `pid`/`pgid`/`create_time` BEFORE it
  ever sends that second go byte -- the gate has not executed anything
  yet at that point, so the record is accurate for the entire time the
  real command could possibly be running. `gate_run` then `os.execvp`s
  into the real command IN PLACE, preserving pid/pgid/session, so no
  further record update is ever needed once it runs.
- **(b) The supervisor's backstop also kills the recorded descendant.**
  On its own `communicate(timeout=...)` expiry (the trampoline itself is
  stuck), `run()` still `killpg`s the trampoline's own pgid as before,
  but now ALSO reads `spawn_file` directly
  (`_backstop_kill_recorded_descendant`): when it names a process group
  distinct from the trampoline's, the backstop verifies it (`pid` +
  `create_time`, ruling out pid reuse), `killpg`s it too, and waits
  (bounded) for it to die.
- **(c) `EXIT_DEADLINE_PASSED` only when the kill is provable.** A new
  exit code, `EXIT_DEADLINE_UNENFORCED` (`128`), is returned instead
  whenever the backstop cannot back its claim with proof: the record
  missing or unparseable, or the process it names surviving the bounded
  wait. `SupervisedJsonCommand.run_json_until` maps it to a new typed
  exception, `profiles.DeadlineEnforcementUnproven`, which
  `CredentialRenewal._invoke_trigger` treats EXACTLY like
  `InvocationDeadlinePassed`/`SnapshotFenced`: `_ClaimLost`, no
  settlement write, no adoption -- the intent is left open for the next
  successor's own recorded-process-group recovery
  (`recover_predecessor_launch`/`kill_recorded_process_group`) to
  resolve, reusing that existing fail-closed path rather than a new one.
- **(d) `run()`'s docstring corrected.** It no longer claims a
  `killpg` of the trampoline's own pgid "reaches it and anything it may
  have spawned"; it now names the exact residual this correction closes
  and how the backstop reaches it independently of the trampoline's own
  cooperation.

Exit-code vocabulary after this correction: `EXIT_DEADLINE_PASSED`
(`124`, spawned-then-provably-killed-at-the-bound, or never spawned at
all), `EXIT_NEVER_SPAWNED` (`125`), `EXIT_SOURCE_DRIFT` (`126`),
`EXIT_SNAPSHOT_FENCED` (`127`), `EXIT_DEADLINE_UNENFORCED` (`128`,
new -- the deadline may NOT have been enforced; never read as a kill).

Required tests: `tests/test_profiles.py`
`test_stalled_trampoline_backstop_kills_the_recorded_child_at_the_deadline`
(the real production supervisor, run by file path; the trampoline is
`SIGSTOP`'d the instant its durable spawn record advances past naming
itself; a real child sleeping 30s -- far past the backstop's own grace
margin -- is killed by the SUPERVISOR's backstop before its
external-effect sentinel can ever appear) and
`test_backstop_cannot_reach_child_returns_unenforced_never_deadline_passed`
(the durable spawn record is removed while the trampoline is stopped;
the supervisor returns `EXIT_DEADLINE_UNENFORCED`, never `124`);
`tests/test_profiles.py`
`test_deadline_expiry_kills_the_whole_descendant_tree_via_the_trampoline`
and `test_native_supervisor_deadline_kills_the_whole_descendant_tree`
stay green (the trampoline's OWN ordinary enforcement is unchanged);
`tests/test_credential_renewal.py`
`test_deadline_enforcement_unproven_is_claim_lost_with_no_adoption` (the
CredentialRenewal-level mapping: `claim_lost`, `trigger_invoked=False`,
zero mirror writes, and the whole event journal for the claim is exactly
its `claimed`/`trigger_intended`/`trigger_started` bracket -- no
settlement or release event of any kind).

#### Packet 1, second pass -- one recorded process group, more than one independent enforcer

The first pass above (`72696b8`) did not close the packet: a
pre-submission critique reproduced the reviewer's own scenario against
it. **Everything the first pass says about a trampoline, a backstop
reading `spawn.json`, a `remaining + 10s` grace and pass-through exit
codes is superseded by this section**, and the two first-pass tests it
names (`test_stalled_trampoline_backstop_...`,
`test_backstop_cannot_reach_child_...`) no longer exist.

**What the critique found in `72696b8`.** C1: the backstop fired at
deadline + 10 s, so the reviewer's effect (due 5 s past the deadline)
still landed while the supervisor reported `124`. C2: a trampoline
`SIGKILL`ed after go left nobody enforcing the deadline, and the owner
read the exit as a plain failure -- settled `landed=False`, discarded
`spawn.json`. C3: `recover_predecessor_launch` killed only under
`if malformed:`, so well-formed records authorized a successor beside a
live orphan. I-1: a same-group descendant that outlived its leader was
never killed ("leader dead" was read as proof). I-2: the child's own
exit code passed through and collided with `124`..`128`. I-3: the
owner's margin was shorter than the backstop's worst case, and its own
timeout was reported as a journaled kill.

**The chain now.**

```
owner --Popen--> SUPERVISOR --Popen--> GATE --execvp--> native child
                      |                (one pid, one pgid, one record)
                      +------Popen--> WATCHDOG (independent sibling)
```

There is no intermediate stage. The gate is started in its own session
(`pgid == pid`), blocked on one go byte; `spawn.json` names it ONCE,
before the final live check and before go, and is never rewritten --
`execvp` keeps pid, pgid and session. Every enforcer kills that one
group with `killpg`, unconditionally, leader alive or not, and "dead"
always means the GROUP is gone (`killpg(pgid, 0)` is `ESRCH`, the leader
pid is verifiably another process, or an enumeration finds no live
member), never that the leader is.

| Interval | What can run | Who enforces, independently |
| --- | --- | --- |
| owner marker check -> supervisor start | nothing | `launch.json` (owner) is the evidence; a successor removes `.owner` under `.owner.lock`, the supervisor re-checks it under the same lock |
| supervisor start -> gate `Popen` | nothing | supervisor dead or stalled: nothing was ever started |
| gate `Popen` -> `spawn.json` | the gate, blocked on go | go is written only after the record, only by the supervisor: a dead supervisor is EOF to the gate; the gate's own wait ends at the absolute deadline |
| `spawn.json` -> go (watchdog armed, final live check, clock re-read) | the gate, blocked on go | same as above; a watchdog that is not armed by the deadline means go is never written (`never_spawned`) |
| go -> absolute deadline | the native child and its same-group descendants | (1) the supervisor's wait, re-reading the WALL clock in short slices, then `killpg`; (2) the watchdog, its own session, polling the wall clock, `killpg` at the same instant; (3) the gate's `setitimer(ITIMER_REAL)`, best effort, leader only |
| leader exits early | same-group descendants | the supervisor `killpg`s the group on EVERY return from its wait; the watchdog still fires at the deadline if the supervisor cannot |
| after the window | anything a record still names | the successor's `recover_predecessor_launch`: supervisor first, then the recorded group, proven dead under the lock before `.owner` is removed |

Stalling or killing any ONE of owner, supervisor, watchdog, gate or
child leaves a live enforcer for the same group at the same absolute
instant. No grace is added to the kill: `POST_DEADLINE_BOUND_SECONDS`
(6 s) only bounds how long the supervisor may take to PROVE and report
afterwards, `SupervisedJsonCommand` refuses an `own_margin_seconds` at
or below it (default 15 s), and the renewal's intent margin (30 s) is
above both.

**No kill of an unrelated process.** Every `killpg` is preceded by the
recorded `create_time` check on the leader pid: a live leader pid with a
different creation time is never signalled (and, because a pid is not
reissued while a group with that id exists, proves the original group
gone). This process's own group and pgid <= 1 are never signalled. An
unreadable creation time is recorded as `0.0` and fails toward killing.

**The verdict travels out of band.** The supervisor's exit code is one
of `0` completed, `122` exec failed, `123` child failed, `124` deadline
killed (group PROVEN dead), `125` never spawned, `126` source drift,
`127` snapshot fenced, `128` unenforced. A child's own code is never
passed through; it is `child_returncode` in `outcome.json`, which is
bound to the launch by a nonce and must agree with the exit code.
Whether anything native executed is reported by the gate over a
close-on-exec pipe, never inferred from a code.

**Unclassified settles nothing.** `unenforced`, an exit without a
verdict for this launch's nonce (supervisor killed, crashed), a verdict
that disagrees with the exit code, and the owner's own wait expiring are
all `DeadlineEnforcementUnproven`: `_ClaimLost`, no adoption, no
settlement, no release, and the snapshot -- `.owner`, `spawn.json`,
`unenforced.json` -- RETAINED. The owner's `TimeoutExpired` is never
`ProbeTimedOut`.

**Recovery.** `recover_predecessor_launch` kills and proves dead the
recorded supervisor and the recorded group in the ordinary path exactly
as in the malformed one. Anything named that survives the bounded wait
is `PredecessorStillAlive`; with `unenforced.json` present the proof
additionally needs a usable identity for the spawned group (from
`spawn.json` or embedded in the marker) and an elapsed recorded
deadline, else `PredecessorEnforcementUnproven`. Both -- and an
`OSError`/`psutil.Error` from the pass itself
(`predecessor_recovery_failed`, formerly swallowed) -- are typed
`_GrantRefused` reasons: the grant is skipped this tick, nothing is
discarded, nothing is journaled, `.owner` stays. A later pass whose
kill takes converges.

The snapshot directory -- the launch evidence -- is discarded only
AFTER the successor's settlement (`trigger_landed`/`trigger_abandoned`)
has committed, by `_reconcile_pending_trigger`; recovery itself removes
only `.owner`, under the lock. It used to be discarded at the end of
recovery: a settlement that then failed to commit (a lost claim, a busy
database, a crash) left the replay with no evidence, and whenever the
journaled owner was a still-live process -- the ordinary case once an
unclassified launch leaves its owner running -- every later pass
refused `predecessor_launch_unproven` until that process exited
(`tests/test_credential_renewal.py`
`test_recovery_interrupted_before_the_settlement_replays_and_converges`).

One `unenforced.json` needs no operator: the owner's marker with
`spawn_record_absent: true`. The owner writes it only after it has
REAPED its supervisor and found no `spawn.json` at all (absent, never
unparseable). `spawn.json` is written before go and only by that
supervisor, so go was never written and never can be -- an unrecorded
gate reads EOF. Recovery re-checks under the lock that there is still no
record (a malformed one stays refused) and that any recorded supervisor
is dead, then converges.

**Operator procedure for `predecessor_enforcement_unproven` that does
not clear.** It means `unenforced.json` exists in
`<snapshot root>/<intent event id>/` and no record names the spawned
group. Confirm no native process of that invocation remains (the
marker's `written_at`/`reason`, `supervisor.json`, `watchdog.json` and
`ps -o pid,pgid,lstart,command` are the evidence), then remove
`unenforced.json`; the next tick's recovery proceeds normally. Never
remove `.owner` by hand.

**Known limitation, unchanged in scope from c7fe139d.** `killpg`
reaches every descendant that STAYS in the recorded group, including
one that double-forks inside it or outlives its leader. A descendant
that calls `setsid()`/`setpgid()` itself leaves the group; no enforcer
here reaches it, and `124` claims only that the recorded group is dead.
POSIX offers no unprivileged containment for that on macOS; the native
CLI does not daemonize, and the invocation fence plus the adoption CAS
-- never this kill -- keep such an escapee's result from being adopted.

Tests, all real processes launched by file path
(`NATIVE_SUPERVISOR_PATH`) unless noted, in `tests/test_profiles.py`:

- Required test 1 (the stalled intermediate):
  `test_launcher_stalled_immediately_after_recording_the_child_never_lets_it_land`
  (the reviewer's own seam) and
  `test_effect_inside_the_former_grace_window_never_lands_with_one_enforcer_stalled`
  (`[watchdog]`, `[supervisor]`; the reviewer's timings, C1).
- Required test 2 (no false claim):
  `test_supervisor_reports_unenforced_and_marks_it_when_the_group_survives_its_kill`
  (the production `run()` in process so the kill primitive can be made
  a no-op; the gate and the watchdog are real) and
  `test_child_exit_code_never_collides_with_a_control_outcome`,
  `test_shell_style_codes_and_exec_failure_are_out_of_band` (I-2).
- Required test 3, retained by name:
  `test_deadline_expiry_kills_the_whole_descendant_tree_via_the_trampoline`,
  `test_native_supervisor_deadline_kills_the_whole_descendant_tree`.
- C2: `test_supervisor_sigkilled_after_go_leaves_the_child_dead_at_the_deadline`,
  `test_owner_treats_a_killed_supervisor_as_unproven_and_retains_the_evidence`.
- C3: `test_recover_predecessor_launch_kills_a_live_post_go_orphan_with_valid_records`,
  `test_recover_predecessor_launch_refuses_typed_while_a_recorded_group_survives`,
  `test_unenforced_marker_without_a_usable_record_keeps_the_successor_refused`,
  `test_supervisor_dead_before_any_spawn_record_converges_without_an_operator`,
  and the formerly vacuous spawn-before-record test, now
  `test_recover_before_spawn_record_leaves_the_unrecorded_gate_unable_to_execute`.
- I-1: `test_descendant_outliving_its_leader_is_killed_when_the_leader_exits`,
  `test_descendant_of_a_dead_leader_is_killed_at_the_deadline_by_the_watchdog`.
- I-3: `test_owner_wait_expiry_is_unproven_never_a_journaled_kill`,
  `test_owner_margin_must_exceed_the_supervisor_post_deadline_bound`.
- Minor: `test_go_is_never_written_after_the_deadline`,
  `test_launch_records_are_fsynced_file_and_directory`,
  `test_supervisor_wait_follows_the_wall_clock_not_its_monotonic_timeout`.

In `tests/test_credential_renewal.py`:
`test_unclassified_supervisor_exit_settles_nothing_and_retains_the_snapshot`
(the production trigger and launch chain; then a successor proves the
group dead, settles the start `abandoned` and lands exactly one
refresh),
`test_successor_of_an_unenforced_launch_invokes_nothing_until_it_is_proven`
(C3 through `tick`: refused `predecessor_enforcement_unproven`, zero
native invocations, everything retained, until the launch's real
deadline has passed and the group is proven dead),
`test_recovery_refusals_are_typed_fail_closed_and_discard_nothing`,
`test_unexpected_recovery_error_propagates_without_a_discard`, and the
mapping test `test_deadline_enforcement_unproven_is_claim_lost_with_no_adoption`.

**Review of `abce355` (the preserve writers' held transaction).** The
two `preserve` call sites hold `BEGIN IMMEDIATE` across the production
store's `security` calls. `SecurityCommandCredentialStore.preserve` and
`restore_preserved` made their READS synchronously (`subprocess.run`,
up to the store's own 30 s each) before their first `await`, so a hung
`security` held SQLite's write lock and the event loop past the switch
deadline. Every `security` call inside a mutating method now goes
through `_run_async`, so `_mutate_under_budget`'s cancellation kills it
at the shared deadline and the transaction rolls back
(`tests/test_account_switch.py`
`test_preserve_lock_hold_is_cut_off_at_the_switch_deadline_when_security_hangs`).

#### Packet 2 (Important) -- the two schema-version assertions `0127` left behind

**The defect.** Migration `0127_credential_invocation_fences.sql`
advanced the applied schema maximum from 124 to 127, but
`tests/test_cli.py::test_init_creates_runtime_database` and
`::test_work_graph_repair_worktree_identities_converts_pre_0123_pending_shapes`
stayed pinned at the literal `124`.

**The fix.** Both assertions now compare against
`_max_migration_version()`, a small test-local helper that derives the
expectation from the migrations directory itself (the highest
`NNNN_*.sql` file number) rather than a hand-maintained literal, so it
stays correct across this or any future renumbering; their comments now
name `0127_credential_invocation_fences` and the sound `0125`/`0126` gap
(`Database._apply_migrations` applies every migration file whose version
is not yet recorded, never merely `version > max`, so a numbering gap is
harmless).

A repository-wide grep for other `schema_version() == 124`-style pins
this candidate's own `0127` invalidates found two more test modules with
the SAME defect (a full `Database.open()` reaching the current maximum,
pinned to the literal that was correct only before `0127`):
`tests/test_merge_effect_inclusions_migration.py` (7 sites: 3 in
`test_clean_upgrade_replay_and_rollback_converge`, 2 in
`test_competing_opens_converge_on_one_schema_122`, 1 each in
`test_included_effect_id_is_not_null_on_a_fresh_schema_122_database` and
the module's own reopen check) and
`tests/test_candidate_pull_requests_migration.py` (3 sites across
`test_legacy_schema_120_rows_survive_the_upgrade_with_corrected_columns`
and
`test_same_head_different_base_is_unambiguous_and_same_base_replay_is_one_effect`).
Both modules now derive the same way via their own local
`_max_migration_version()` helper.

Two further stale pins were found and left UNCHANGED, because they
reproduce identically at `base_sha` (long predating `0127`, never caused
by this candidate): `tests/test_legacy_upgrade.py`'s module-level
`CURRENT_SCHEMA = 91` (explicitly commented "keep as a literal", last
bumped at INFRA-301 and never touched across the ~35 migrations since)
and `tests/test_graph_verification_evidence.py::
test_schema_105_legacy_verification_binding_upgrades_without_crashing`'s
`db.schema_version() == 106`. Both are out of this candidate's scope --
the same carve-out this correction's own evidence already drew for
`test_cli.py`'s other three pre-existing failures.

Required tests: `tests/test_cli.py::test_init_creates_runtime_database`,
`::test_work_graph_repair_worktree_identities_converts_pre_0123_pending_shapes`,
and `tests/test_cli.py -k "schema or init or migration"`.

### Schema

Migration `0127_credential_invocation_fences.sql` is the only schema
change in this correction. It is purely additive (one new table, two
new partial indexes) and requires no `_COMPATIBILITY_STEPS` preflight
entry: unlike `github_merge_effect_inclusions` (0122) or the custody
tables before it, `credential_invocation_fences` has no history of
being independently pre-created by another deployment path.

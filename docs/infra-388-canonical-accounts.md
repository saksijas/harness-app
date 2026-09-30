# INFRA-388 slices A+B: canonical account stores and verified seat identity

`config/accounts.yaml` (optional; see `config/accounts.example.yaml`)
registers CANONICAL account stores: one directory per enrolled account,
holding that account's complete, natively renewable credential. They are
READ-ONLY for the runtime. Seats (`config/profiles.yaml`) stay the only
directories the runtime ever writes. Both families may use the same alias
text (seat `max-a` and canonical `max-a` are different accounts on the
operator's host), so every API takes an explicit kind.

## Registry (`profiles.AccountRegistry`)

- Schema: `{accounts: [{alias, config_dir}, ...]}`, validated exactly like
  `profiles.yaml` (opaque lowercase aliases, non-empty paths, no extra keys,
  unique aliases and directories).
- Invariant: no canonical `config_dir` may equal, contain, or be contained
  in any seat `config_dir` (`AccountRegistry.load(path, seats=...)` refuses;
  `check_disjoint` proves it against any seat registry).
- Lookups: `get(kind, alias)`, `config_dir(kind, alias)`,
  `launch_env(kind, alias, base)`, `kind_of(config_dir)` (canonical wins,
  including nested paths; seat only by exact match; else `None`),
  `alias_of(kind, config_dir)`.
- Migration (legacy overlap): `~/.claude-max-a..e` historically doubled as
  seat and account store. Keep them as seats. Enrol each account ONCE with
  a native `claude` login into `~/.claude-accounts/<alias>`, then
  `python -m hermes_orchestrator.account_switch verify-account --kind
  canonical --alias <alias>`. A mutable seat store is never a canonical
  source: nothing copies a seat credential into a canonical alias and
  nothing auto-enrols.

## Write guard (`AccountSwitch._assert_writable_seat_store`)

One predicate, called immediately before every mutating store call:
adoption `write_access_only`, `refresh_mirror`'s `write_access_only`,
`preserve`'s source directory, and the rollback restore
(`restore_preserved`, or the access-only re-mirror of a canonical source).
Also applied in `_begin` so a seat whose directory is canonical (or
unregistered) refuses before the fence. Refusal: `canonical_store_protected`,
zero writes. Native same-account renewal is the canonical directory's own
`claude` process refreshing its own item; the runtime performs no such write.

## Verified identity (`_probe_verified`, Sol correction 71a462c7 packet 1)

Causal evidence rule, exactly. Every operation that needs a directory's
account UUID runs `_probe_verified(kind, alias)`:

1. `IdentityEvidencePort.snapshot(config_dir)` BEFORE the probe -- the
   login artifact's `oauthAccount` (`LoginAccount`: `accountUuid`,
   `profileFetchedAt`) plus the file's mtime and size;
2. THIS operation's own bounded native turn under that `CLAUDE_CONFIG_DIR`
   (`IdentityTurnPort.turn`, production `ClaudePromptTurnIdentity`; off
   the event loop under the attempt's budget) -- see "Verified behaviour
   (2026-09-19)" below for why this is a `claude -p` turn and not `auth
   status`. A turn that reports the directory not logged in refuses
   `grant_revoked` when the store holds a complete credential and
   `account_identity_unverified` otherwise; a turn that errors, times out
   or yields no JSON result refuses `account_identity_unverified`. Zero
   writes; the passive read below does not run;
3. the passive `claude auth status --json` read (`_probe_account`:
   `orgId`/`email` for `account_fingerprint`, `configDirectory` for
   `identity_probe_mismatch`, `loggedIn` for `grant_revoked`);
4. `snapshot` again AFTER the probe;
5. `IdentityEvidencePort.verified_account_uuid(before, after,
   probe_started_at, now)` decides.

The default port, `ProfileFetchedAtEvidence`, accepts the after-artifact
only when ALL hold: it carries a parseable `profileFetchedAt`; the stamp is
not later than `now + DEFAULT_IDENTITY_ARTIFACT_SKEW` (5 min -- a
future-dated artifact is implausible, whatever it claims); the stamp is not
older than the probe start truncated to the second (critique F3: the client
stamps at second/millisecond resolution); and the artifact CHANGED across
the probe -- the whole snapshot differs and, when the pre-probe artifact
already carried a stamp, the new stamp is STRICTLY greater. A stale
artifact from the very same second as the probe start, a future-dated one,
and any artifact the probe left untouched therefore refuse
`account_identity_unverified` (zero writes). No artifact at all refuses
`account_identity_unavailable` where an identity is required (a seat with
no artifact yields `None` where it is not).

Why change detection is the causal check: the native artifact carries no
nonce the runtime could plant, so the probe run itself is the causal event
-- this operation took the before-snapshot, ran its bounded turn, and only
a rewrite that landed between its two snapshots with an advanced stamp can
satisfy the rule. It fails closed when the native run does not rewrite
the artifact. The port is injectable (`AccountSwitch(identity_evidence=...)`)
so a stronger check (a server round trip echoing a nonce/version) can
replace it without touching any caller.

### Verified behaviour (2026-09-19)

Live evidence: `/Users/josystem/Work/harness/artifacts/agent-orchestration/
infra388-v0-native-refresh-evidence.md` (bounded verification on the
canonical `max-e` store, 2026-09-19 20:32-20:36 UTC, identity labels only;
its CORRECTION and Final conclusion supersede its first three
observations, which were an `env -i` artifact). Findings, in order:

- `claude auth status --json` is PASSIVE. Under a proper environment it
  reports `loggedIn` from the stored credential and performs NO refresh
  (Keychain item mdat, `expiresAt` and access-token digest unchanged) and
  NO artifact rewrite (`profileFetchedAt`/mtime unchanged). It is
  therefore neither a refresh trigger nor a source of causal identity
  evidence; K1's rule as first shipped (auth status as the probe) would
  have refused every production verification `account_identity_unverified`.
- One bounded minimal native turn -- `claude -p "Reply with exactly
  RENEWAL_OK and nothing else." --model haiku --max-turns 1
  --output-format json --no-session-persistence` -- completed in ~8 s
  (rc 0, `is_error` false), ROTATED the expired access token (new
  digest, `expiresAt` +8 h, refresh grant retained, `subscriptionType`
  max) and REWROTE the login artifact: `profileFetchedAt` advanced from
  2026-09-18 19:11:17Z to 2026-09-19 20:35:55Z, mtime and size changed.
  The bounded turn is the demonstrated trigger and the demonstrated
  causal probe.
- Environment rule. The seat shell defines a `claude` FUNCTION that
  rewrites `CLAUDE_CONFIG_DIR` by cwd: the real binary must be exec'd
  directly (an argv list, never a login shell). `env -i` makes the
  Keychain unreadable (even a fresh seat reports `loggedIn: false`): the
  turn runs under the daemon's own environment with every `CLAUDE*`
  variable (`CLAUDE_CONFIG_DIR`, `CLAUDECODE`, `CLAUDE_CODE_*`,
  `CLAUDE_PID`, `CLAUDE_EFFORT`, ...) and every provider-route key
  (`provider_routes.MAX_ROUTE_SCRUBBED_KEYS`) removed, then
  `CLAUDE_CONFIG_DIR=<probed dir>` -- the ONE config-dir source
  (`account_switch.identity_turn_environment`).

Identity probe contract, as implemented:

- `IDENTITY_TURN_ARGV`: exactly the argv above; `ClaudePromptTurnIdentity`
  runs it through a bounded `profiles.SubprocessJsonCommand`
  (`DEFAULT_IDENTITY_TURN_TIMEOUT_SECONDS`, 60 s; observed ~8 s) and
  classifies the structured result only: `is_error` false ->
  `IdentityTurn(logged_in=True)`; `is_error` true with the CLI's "Not
  logged in" result (exit status 1, JSON still printed) ->
  `logged_in=False`; anything else -> `logged_in=None` with a fixed
  failure label (`turn_error`, `probe_timed_out`, `process_failed`,
  `spawn_failed`, `malformed_output`). The turn's text never leaves the
  port; nothing from it is journaled.
- `ClaudeAuthStatusIdentity` (the production `AccountIdentityPort`) keeps
  `auth status` for the passive reads and carries the turn as
  `.turn(...)` (a composed `ClaudePromptTurnIdentity`; an injected
  `JsonCommand` runner is shared by both, so a composition test's one fake
  `claude` answers both families). `AccountSwitch(identity_turn=...)`
  overrides it; a composition whose identity port has no `turn` and no
  explicit `identity_turn` is a `TypeError` at construction, never a
  verification that silently fails closed.
- `IdentityEvidencePort`/`ProfileFetchedAtEvidence` are unchanged: the
  artifact must CHANGE across the turn, the stamp must strictly advance
  past the pre-turn value, lie at or after the turn's start (truncated to
  the second) and within `DEFAULT_IDENTITY_ARTIFACT_SKEW` of the
  operation's clock.
- COST: one minimal model turn on the probed account per verification.
  `_probe_verified` therefore runs only at enrolment (`verify-account`),
  switch boundaries (`execute`/`destination_verified`, every
  `_read_destination_for_write`, the login supersede) and the renewal
  owner's source proofs -- never per maintenance tick. Passive reads
  (`audit-stores`, `_probe_account` on an access-only seat, the adoption
  barrier's `auth_status`) cost nothing and produce no evidence.
- Design consequence for the renewal owner (`credential_renewal`): the
  identity turn that proves the source BEFORE the trigger is itself the
  demonstrated refresh -- a due source is rotated by the proof's turn,
  and the owner's read-before/read-after comparison already spans it.

Applied to: the destination at `destination_verified` and at every
`_read_destination_for_write` (adoption and mirror refresh), a seat holding
a complete credential (at `execute` and `destination_verified`),
`verify_alias`, and the login supersede. A seat running an access-only
mirror takes its UUID from its newest `bound` row.

Canonical stores must be COMPLETE (packet 1): `verify_alias --kind
canonical`, `execute`'s pre-fence check, `destination_verified` and every
`_read_destination_for_write` refuse `canonical_credential_incomplete`
(zero writes) for a readable canonical store without a refresh grant -- an
access-only canonical store is a mirror of something else, never an
enrolled account, and is never adopted from or re-mirrored.

## Expected-version protocol (correction 71a462c7 packet 2)

A native probe may itself mutate the store it probes (the client renewing
a near-expiry token). Every write that depends on a probe therefore
follows one protocol, `ProbedCredential`: read the store (`version_before`)
-> causal probe (`_probe_verified`) -> re-read (`version_after`,
`credential`). Only the POST-probe credential is ever written.

- `_read_destination_for_write` (adoption write step, both mirror-refresh
  steps): `version_before` must equal the frozen/intended version when one
  is given (`destination_account_changed` otherwise, as before); the
  verified UUID and auth-status fingerprint must match the frozen identity;
  `version_after` must equal that version too, else
  `credential_changed_since_probe` (zero writes; the journaled intent stays
  for reconciliation; an adoption can only be abandoned and begun anew
  against the current credential, a mirror refresh supersedes its intent
  on the next run). With no expected version (the pre-intent refresh read)
  `version_after` is what the intent names -- a probe that renewed the
  destination is mirrored as the NEW token, never the obsolete one.
- `_require_destination_unchanged`, IMMEDIATELY before each
  `write_access_only` (after the seat probe that runs in between, under
  the write lock): the live destination must still hold `version_after` and
  its artifact the verified UUID; the credential written is this final
  re-read. Drift: `credential_changed_since_probe`, zero writes.
- `verify_alias`: the store is re-read after the probe; inside the write
  transaction, before ANY decision (even the zero-write "already bound"
  replay), the live store must hold that exact version and the artifact
  the verified UUID (`credential_changed_since_probe`, no binding). The
  binding journals `credential_version`.
- `_supersede_by_login`: after the causal probe the seat store is re-read
  and must still be the COMPLETE credential that was detected, with the
  verified UUID in the artifact; the same comparison runs again inside the
  supersede's transaction immediately before its rows. A store that moved
  again refuses `credential_changed_since_probe` with zero writes (no
  supersede row, no rebind, no abandonment); the pending intent stays and
  the next resume detects the login that is actually there.

Post-effect reconciliation stays the existing intent/receipt idiom: the
exact written version is the receipt (`store_adopted.after_credential_
version`, `mirror_refreshed.destination_credential_version`), and replay
reconciles by re-reading the live store against the intent.

Payloads: `begun.seat_account_uuid_fingerprint`,
`destination_verified.{seat,destination}_account_uuid_fingerprint`,
`bound.account_uuid_fingerprint` beside `account_fingerprint`.
`ProfileCapacityEvidence.linked_aliases`/`account_uuid_fingerprint` prefer
the UUID and fall back to `account_fingerprint`, so old rows keep grouping;
`account_fingerprint(alias)` stays the probe-comparable `orgId|email` value.

## Alias bindings (`account_alias.bound`, aggregate `account_alias:<kind>:<alias>`)

Payload `{kind, alias, account_uuid_fingerprint, account_fingerprint,
config_dir_fingerprint, reason, previous_account_uuid_fingerprint, ...}`
(+ `credential_version`, `credential_complete`, `shared_with`,
`share_reason` from `verify-account`).
Written for a canonical alias ONLY by `verify-account --kind canonical`
(`first_verification`, `operator_reassign`) -- critique F6: a switch never
binds a canonical alias implicitly; an unbound canonical destination
refuses `alias_unbound` in `execute`'s pre-fence check (zero events) and
again inside `destination_verified`'s transaction (the fence row only).
Seat aliases are bound at every `bind` (`account_switch`), by
`verify-account --kind seat` (`verified_login`) and by a login supersede
(`manual_login`). A canonical alias verifying as a different UUID refuses
`alias_reassigned` (zero writes; `execute` pre-checks it before the fence)
unless `verify-account --reassign --reason ...` journals the operator's
reason. Seat aliases rebind freely: a seat legitimately changes account.

One verified account, one canonical alias (correction 71a462c7 packet 1):
inside the binding transaction `verify_alias` looks up the NEWEST
`account_alias.bound` of every OTHER canonical alias
(`_canonical_aliases_bound_to`); when one already names this UUID the
binding refuses `canonical_uuid_already_bound` naming that alias, zero
writes -- the duplicate-account enrolment the correction observed can no
longer happen silently. The only way through is the explicit reviewed
sharing contract `verify-account --kind canonical --alias B --share-with A
--reason ...` (`share_with` must name exactly the holding alias; a
non-holder or a missing reason is refused), journaled on the binding as
`shared_with` / `share_reason`.

## Preservation order (`_preserve_seat_credential`)

Critique F2: a complete seat credential is ALWAYS preserved before any
seat overwrite; `canonical:<alias>` is a source only for a seat that is
already access-only.

1. A complete seat credential is preserved from the seat store
   (`seat_store`) -- even when its account is also enrolled canonically.
   `preserve` is idempotent, keyed by the account, never a canonical
   directory. A rollback restores exactly this item (`restore_source`
   `preserved`), so the seat keeps its own refresh grant and native
   renewal.
2. An access-only seat whose newest `bound` row names a canonical
   destination that is still bound to the seat's UUID and still reads
   complete: nothing is preserved (`canonical:<alias>`).
3. Otherwise an existing complete preservation is reused; never
   overwritten.
4. Otherwise the prior seat-kind destination profile is preserved from,
   after a fresh probe proves it still runs the seat's account.

## Rollback of a canonical-sourced (access-only) seat

`rollback_intended` carries `restore_source: canonical:<alias>`,
`restore_credential_version` and `restore_expires_at` (the canonical
store's version and expiry at intent time) and `mirror_owner_switch_id`:
the seat's newest `bound` row, which must name `(canonical, alias)`.
Inside the rollback's write transaction the owner is re-proven (newest
bound row, completed, adopted), the canonical store is re-read (must be
complete and still bound to the seat's UUID) and its CURRENT version is
mirrored access-only; then, when that version differs from the owner's
newest mirror state, `account_switch.mirror_restored` is journaled ON THE
OWNER (`before_credential_version`, `destination_credential_version`,
`destination_expires_at`, `rolled_back_switch_id`,
`rollback_intent_event_id`, `supersedes_intent_event_id`).
`_latest_mirror_state` reads it and it closes any pending mirror-refresh
intent of the owner, so the owner's `refresh_mirror` -- what slice C
drives through the seat's newest `bound` row -- keeps agreeing with the
live seat store after the canonical store rotates. The rolled-back switch
is abandoned and owns nothing; a missing or mismatching owner is
`rollback_restore_failed` (intent pending). A competing `refresh_mirror`
on the owner that read its journal before this commit loses its own
revision CAS (`stale_phase`).

The crash receipt (correction 71a462c7 packet 7): the live seat store is
compared, inside that transaction, against THREE acceptable versions --
the canonical store's current version (already restored), the mirror the
switch wrote (restore now), and the intent's RECORDED
`restore_credential_version`. When the restore landed, the process died
before `rolled_back`, and the canonical store renewed before the replay,
the seat holds exactly the recorded version: the replay recognizes it as
the landed restore with zero writes -- `rolled_back` names it
(`restored_credential_version`, `already_restored`,
`landed_from_intent_receipt: true`) and `mirror_restored` on the owner
records that version with the intent's recorded expiry, so the owner's
own `refresh_mirror` advances the mirror from it to the current canonical
version under its intent/receipt protocol (or refuses `seat_store_changed`
with zero writes until the replay has landed, when it ran first). Manual-
login detection and ownership are untouched: a COMPLETE credential of any
other version is a login (`superseded_by_login`, never written over) and
`seat_store_changed` still covers every other access-only content. On
75bd3da this scenario refused `seat_store_changed` forever.

## Revoked grants

A store reading with empty access AND refresh tokens, or a complete store
whose fresh probe reports it logged out, refuses `grant_revoked` for that
store (zero writes, zero deletes). `audit-stores [--kind ...]` reports every
registered store (`ok`, `grant_revoked`, `not_logged_in`, `unreadable`,
...) with zero writes. `ClaudeProfileProbe` reports login expiry as
`not_logged_in`, distinct from `not_first_party_subscription`; neither
produces a capacity observation.

## Manual seat logins (uniform live-store reconciliation)

`_expect_seat_store` runs before every pending write (adoption intent,
adoption write, rollback, mirror refresh, bind) and -- critique F4 --
ONCE MORE immediately before each `write_access_only`, after the native
probe subprocess that precedes it (`adopt_write_final`,
`refresh_mirror_write_final`), so a login landing inside that 1-3 s
window is caught, never overwritten. A live seat store holding
a COMPLETE credential of an unexpected version (something the runtime never
writes) is a manual login: the enclosing transaction rolls back (zero
writes) and `_supersede_by_login` proves the login fresh (probe +
verified UUID; unverifiable contents keep the old `seat_store_changed`
refusal with the intent pending). Critique F5: when the verified UUID is
the seat's OWN account frozen at `destination_verified` (the seat held a
complete credential of its own there) and the switch has not adopted the
store, it is the seat's native token rotation, not a login:
`source_credential_rotated`, zero writes, no supersede/rebind/abandon,
the switch stays open (abandon closes it with nothing to restore; a new
switch verifies the fresh version). Otherwise the supersede, in one
transaction, journals
`account_switch.superseded_by_login` (closes every pending intent), the
seat alias rebind (`manual_login`, kind `seat` only -- never a canonical
alias), and, for an open switch, `account_switch.abandoned`. Refusal:
`seat_store_changed_by_login` with `terminal="abandoned"` (open) or
`"completed"`; `abandon` returns the abandoned outcome. An account with no
canonical enrolment is bound all the same and keeps working; a settled
switch already bound to the login is a zero-write replay.

## Sol correction b1781394 (packets 1, 2, 6; the typed origin of packet 5; the probe environment of packet 3)

### Compared state: the grant-shape digest (packet 1)

`_live_version(credential)` stays the MIRROR version (`sha256(accessToken)
[:16]`) -- an access-only seat mirror never carries the grant, so it is what
every seat-store comparison and every receipt records. The state compared
at a boundary that decides about a COMPLETE credential is
`_grant_version(credential)` = `sha256(access_version | refresh_present |
refresh_digest)[:16]` (`refresh_present` is `1`/`0`; `refresh_digest` is
`sha256(refreshToken)[:16]` or empty). A refresh grant removed or replaced
beside an unchanged access token changes it. It is compared by
`_require_store_unchanged_since_probe` (`expected_grant_version`: the
`verify_alias` boundary and both halves of the login supersede) and by
`_require_destination_unchanged` (the live destination against the probed
credential, immediately before each `write_access_only`). `verify_alias`
journals it on the binding as `credential_grant_version` beside
`credential_version`.

### `verify_alias` at the boundary (packet 1)

Inside the binding transaction, before ANY decision: the live store must
hold exactly the post-probe access version AND grant shape, the artifact the
verified UUID, and -- for a canonical alias -- the store must be COMPLETE
(`require_complete=True`); otherwise `credential_changed_since_probe`
(origin `source` for a canonical alias, `seat` for a seat), zero writes,
even for what would have been an `already_bound` replay. The one-canonical-
alias-per-UUID rule (`_require_canonical_uuid_unshared`) runs BEFORE both the
first-bind and the replay return: every OTHER canonical alias whose newest
binding names the verified UUID must be covered by an explicit sharing
contract -- `--share-with` naming it now, this alias's own binding
journaling `shared_with` = that alias, or that alias's binding journaling
`shared_with` = this alias. Anything else is `canonical_uuid_already_bound`
naming the unshared holder(s), zero writes (a pre-existing unshared
duplicate binding is therefore refused on replay instead of silently
accepted). A contract stated on a replay is JOURNALED (a same-UUID binding
with reason `sharing_contract`, `shared_with`, `share_reason`) so it passes
the next replay without being restated; only a journaled contract ever
passes silently.

### Intent / effect / receipt around every external-store operation (packet 2)

The SQLite transaction cannot lock the Keychain, and the database writer
lock is never held across a native model turn. Every operation follows one
protocol:

| operation | (a) intent, SHORT tx, revision CAS | (b) native turn / probe -- OUTSIDE any write tx | (c) immediately before the effect (inside the short effect tx) | (d) post-effect read | (e) terminal transition |
| --- | --- | --- | --- | --- | --- |
| alias binding (`verify_alias`) | the evidence is the probe's own (no journal row; the binding IS the effect) | `_probe_verified` + post-probe re-read | live store: exact version, grant shape, UUID; canonical complete; uniqueness rule | after the `account_alias.bound` append, before commit: the same comparison -- drift rolls the row back | the row commits only when (d) matched |
| manual-login supersede (`_supersede_by_login`) | the pending intent it closes | `_probe_verified` of the seat + post-probe re-read (grant shape included) | same comparison under the write lock | after the supersede/rebind/abandon rows, before commit: the same comparison -- drift rolls them back | rows commit only when (d) matched |
| adoption write (`_adopt_store`) | `store_adopt_intended` (exact destination version + verified UUID, seat `before` version) | `_read_destination_for_write` (turn + post-probe re-read), `_expect_seat_store`, `_probe_account` of the seat | linkage proof + CAS; seat still `before` (`adopt_write_final`; a login supersedes); destination still `version_after` + grant shape + UUID | `_require_written_seat_version` (`adopt_write_receipt`): the seat reads back as the written version, else no receipt (a login -> supersede; other content -> `seat_store_changed`, intent pending) | `store_adopted` in the same short tx, only when (d) matched |
| mirror refresh (`refresh_mirror`) | `mirror_refresh_intended` (before/after versions, verified UUID) | seat pre-check + `_read_destination_for_write` (turn) | CAS; seat still `before` (`refresh_mirror_write_final`); destination still `after` + grant shape + UUID | `_require_written_seat_version` (`refresh_mirror_write_receipt`) | `mirror_refreshed` in the same short tx |
| rollback restore (`_complete_rollback`) | `rollback_intended`, advanced by `rollback_restore_advanced` (packet 6) | none (store reads only) | CAS; owner/binding re-proven; canonical store exactly the advanced version; seat still the mirror (`rollback_write_final`) | read-back equals the advanced version else `_RestoreUnverified` | `mirror_restored` (owner) + `rolled_back` in the same short tx |

A mutation landing after the last pre-effect check is detected by the
post-effect read and never receipted; the pending intent stays for the next
transition's live-store reconciliation (already `after` -> receipt only;
still `before` -> redo; a complete credential -> the login supersede;
anything else -> the typed drift refusal). The external write itself is
bounded (`security`, not a model turn) and shares the short receipt
transaction so a competing abandon (which restores under the same lock)
can never interleave between the write and its record.

### Exact rollback restore versions (packet 6)

A canonical re-mirror now runs in two short transactions
(`_complete_canonical_rollback`). Transaction A (CAS, owner and binding
proven) reads the canonical store and the live seat store: already the
current canonical version -> receipt only; exactly one of the versions the
rollback committed to (`_rollback_restore_receipts`: the intent's
`restore_credential_version`, then every `rollback_restore_advanced`
journaled for that intent, each with its `restore_expires_at`) -> the
restore landed before a crash: `rolled_back` names it
(`landed_from_intent_receipt`, `restore_advanced_event_id`) and
`mirror_restored` on the owner records it with the recorded expiry, zero
writes; still the mirror -> a write is needed, and when the canonical
version differs from the newest committed restore version the durable
expectation is ADVANCED first: `account_switch.rollback_restore_advanced`
`{rollback_intent_event_id, previous_restore_credential_version,
restore_credential_version, restore_expires_at, mirror_owner_switch_id,
...}` commits BEFORE the write. Transaction B (fresh CAS) re-proves the
owner, requires the canonical store to still be exactly the advanced
version (`credential_changed_since_probe`, origin `source`, otherwise --
the intent and advance stay pending and the next resume/abandon advances
again), requires the seat to still hold the mirror, writes, reads back and
journals both receipts. The replay therefore recognizes the intent version,
every advanced version and the landed version; a crash after a write that
followed a rotation, followed by another rotation, converges with zero
writes and the owner's `refresh_mirror` advances from the landed version.
Manual-login protection is untouched: a complete credential of any other
version is a login (`superseded_by_login`, never written over). The
`preserved` restore source keeps its single-transaction flow
(`_complete_preserved_rollback`; the preserved item is stable).

### The structured refusal origin (packet 5, typed half)

`AccountSwitchRefused.origin` is one of `REFUSAL_ORIGINS` = `("seat",
"destination", "source")` or `None`: `seat` -- the seat's own store;
`destination` -- the store being switched onto / mirrored from; `source` --
the profile or canonical store holding the seat's account's complete
credential (the full-credential source probe of `_preserve_seat_credential`,
a canonical alias under `verify-account`, the canonical store a rollback
re-mirrors). It is set at every raise site of `grant_revoked` (from the
probe `role` via `_origin_of_role`: `seat`, `destination`, `full-credential
source`/`canonical` -> `source`) and of the other store-scoped reasons
(`destination_store_unavailable`, `canonical_credential_incomplete`,
`credential_changed_since_probe`, `account_identity_unavailable`,
`account_identity_unverified`, `identity_probe_mismatch`,
`source_credential_unavailable`, `source_account_changed`,
`destination_account_changed`); the inherently seat-scoped reasons
(`seat_store_changed`, `seat_store_changed_by_login`,
`source_credential_rotated`) default to `seat`; fence/aggregate/capacity/
deadline refusals carry `None`. `as_payload()` / `from_payload()` carry
`reason`, `detail`, `switch_id`, `terminal` and `origin` through any
journaled refusal (a pre-packet-5 payload replays with `origin` `None` or
the seat-scoped default -- never parsed from `detail`); the CLI's refusal
receipt prints the same fields. Human-readable `detail` is unchanged;
callers (the response watchdog's `grant_revoked` routing) route on
`origin`, never on wording.

### Passive probes under the documented environment (packet 3, environment item)

`AccountSwitch._probe_env(kind, alias)` = `identity_turn_environment(
launch_env)` is THE environment every native identity command runs under:
the bounded turn (`_probe_verified`), the passive `auth status` read
(`_probe_account`) and `audit-stores` alike -- the inherited environment
minus every `CLAUDE*` variable and every provider-route key, plus
`CLAUDE_CONFIG_DIR` = exactly the probed directory. Raw `launch_env` is
never handed to a probe: a daemon started from a Claude session would
otherwise pass `CLAUDECODE`/`CLAUDE_CODE_*`/`CLAUDE_PID` (and its own
`CLAUDE_CONFIG_DIR`) to the passive probe.

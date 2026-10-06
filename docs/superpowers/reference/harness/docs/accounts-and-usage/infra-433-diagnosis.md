# INFRA-433 diagnosis: verify-account refuses freshly logged-in accounts

Scope read from `linear issue view INFRA-433` (body and the Coordinator's
2026-09-22 comment). All evidence below comes from the repository code, the
INFRA-388 evidence file, and the installed Claude Code binaries under
`~/.local/share/claude/versions/` (read as program text only). No
verify-account, login, or probe ran against a real account, and no
credential file or keychain entry was read.

## Correction to the orientation premise

The orientation said "the probe turn succeeds, then its result is misread".
That is wrong. The probe's JSON result is parsed correctly, on 2.1.278 and
on the other versions:

- `ClaudePromptTurnIdentity.turn` -> `_classify_turn_result`
  (`src/hermes_orchestrator/account_switch.py`) decides only on
  `is_error`. `is_error: false` yields `IdentityTurn(logged_in=True)`.
- The issue's live reproduction on 2.1.278 printed `is_error: false,
  result: RENEWAL_OK`, so the turn is classified as completed.
- The 2.1.280 binary builds the `--output-format json` result from the same
  fields (`type`, `subtype`, `is_error`, `num_turns`, `result`,
  `stop_reason`, `session_id`, `total_cost_usd`, `usage`, `modelUsage`,
  `permission_denials`, `uuid`, and optionally `terminal_reason` and
  `api_error_*`). `is_error` is unchanged.

The refusal comes after the turn. It comes from the causal artifact rule,
`ProfileFetchedAtEvidence.verified_account_uuid`, which
`AccountSwitch._probe_verified` calls on two `.claude.json` snapshots taken
before and after the turn:

```
if stamp < probe_started_at.replace(microsecond=0):
    raise IdentityUnverified("oauthAccount.profileFetchedAt predates this operation's probe")
```

The refusal text in the issue matches this check exactly:
`account_identity_unverified ... (oauthAccount.profileFetchedAt predates
this operation's probe)`.

## Exact mismatch

The rule assumes that one minimal `claude -p` turn always re-fetches the
server profile and stamps `oauthAccount.profileFetchedAt = Date.now()`. The
native client re-fetches only when its cached profile is stale.

At process start the client runs its OAuth-profile populate step (called
from init, between `init_after_1p_event_logging` and
`init_after_oauth_populate`). In the 2.1.280 binary:

```
let y=ie(), v=y.oauthAccount?.profileFetchedAt, A=v!==void 0&&Date.now()-v<gP;
if (y.oauthAccount && y.oauthAccount.billingType!==void 0
    && y.oauthAccount.accountCreatedAt!==void 0
    && y.oauthAccount.subscriptionCreatedAt!==void 0
    && y.oauthAccount.ccOnboardingFlags!==void 0 && A || ...) return !1;   // skip
... fetch profile ... profileFetchedAt: Date.now()
```

with `gP=86400000`, which is 24 hours. `/login` stamps
`profileFetchedAt: Date.now()` itself (the login path's `nRt`/profile
write). So after a login, every turn in the next 24 hours skips the
re-fetch and leaves the stamp unchanged. The stamp then predates the
probe, and the rule refuses.

This matches the pattern in the issue exactly. Accounts logged in less
than 24 hours earlier are refused (max-a, max-b, max-c, max-e, and the new
canonical max-f). max-d passed "because its profile happened to be old"
(more than 24 hours).

## Which version changed it: none

The gate is identical in every installed client:

| binary | gate | constant |
|---|---|---|
| 2.1.277 (installed Sep 18) | `Date.now()-T<Gye` | `Gye=86400000` |
| 2.1.278 (installed Sep 19) | `Date.now()-T<Gye` | `Gye=86400000` |
| 2.1.280 (installed Sep 22) | `Date.now()-v<gP` | `gP=86400000` |

The 2026-09-19 contract evidence
(`Work/harness/artifacts/agent-orchestration/infra388-v0-native-refresh-evidence.md`)
was taken on **claude 2.1.277** against a profile stamped
`1789758677427` (2026-09-18 19:11:17Z). The turn at 2026-09-19 20:35:55Z
advanced the stamp. That profile was 25.4 hours old, which is past the
24-hour gate, so the re-fetch happened because the profile was stale. A
minimal turn never re-fetched unconditionally. The contract generalised
from a single stale case, so it has been wrong since INFRA-388 on every
client version. The installed 2.1.278 client and the later 2.1.280 client
did not change it.

## Why a successful probe reads as failure

Timeline for a store logged in at T0 and verified at T1, with
T1 - T0 < 24 hours:

1. The before-snapshot has `profileFetchedAt = T0`.
2. The turn authenticates with the stored credential (`is_error: false`).
   The client sees a profile younger than 24 hours and does not re-fetch.
   The stamp stays T0.
3. The after-snapshot has `profileFetchedAt = T0 < T1`. The rule raises
   "predates this operation's probe", and `_probe_verified` refuses with
   `account_identity_unverified`.

The accounts the rule cannot verify are exactly the ones just logged in.
This is the inversion the issue describes.

## Fix direction

The first candidate (9d63a29a) accepted an unchanged stamp younger than
24 hours on a canonical store. The security critique of 9d63a29a (B1)
showed that this drops the only step that maps the stored token to an
`accountUuid`. The keychain credential carries no account id. `auth
status` reads `orgId` and `email` from the same `.claude.json`. A
successful turn only proves the token is live for some account. The
profile re-fetch is the one place where the server says which account the
token belongs to. A canonical directory holding account A's credential
under a `.claude.json` that names B then bound B for the whole 24-hour
window. That acceptance and its `NATIVE_PROFILE_TTL` window are removed.

The fix forces the re-fetch instead. Keep the causal rule as it is (a
stamp that the probe advanced). When the probe turn completes but leaves
`oauthAccount` unchanged, `AccountSwitch._prove_by_forced_refetch` runs:

1. It creates a Harness-owned scratch directory
   (`<state_dir>/account_switch/identity-refetch/identity-refetch-<random>`).
   The directory gets the store's `.claude.json` with `profileFetchedAt`
   removed. The client's gate then always re-fetches. It also gets an
   access-only mirror of the store's post-turn credential. There is no
   refresh token, so nothing can rotate, and INFRA-388's rule of one
   holder per refresh grant is untouched. If the scratch keychain item
   already holds anything, it is never written or deleted.
2. It runs one minimal turn under the scratch directory.
3. The causal rule must hold on the scratch copy, and the re-fetched
   `accountUuid` must equal the store's artifact. Otherwise the result is
   `account_identity_unverified`.
4. A `finally` block deletes the scratch keychain item (only when this
   call wrote it) and the directory, on success and on every failure.

This follows the credential-renewal snapshot pattern. The copier
(`LoginArtifactCopier`) is now shared, and it strips the stamp for both
uses. The same stamp problem hit renewal (critique I1). Renewal's proof
turn ran on a snapshot that copied `.claude.json` with its fresh stamp.
So a renewal between about +8h and +24h after a login was refused after a
real rotation. The shared copier fixes that as well.

The proof does not depend on the 24-hour constant and applies to every
store kind. Seats verify the same way as canonicals. A seat whose mirror
belongs to another account than its stale `oauthAccount` names is
refused.

### Who writes a canonical store (critique I2)

An earlier version of this note said Harness never writes a canonical
directory. That is wrong as stated. `AccountSwitch` never writes one:
every write goes through `_assert_writable_seat_store`. But credential
renewal writes the rotated credential back into the live canonical
keychain item (`CredentialRenewal._finish_trigger`, the adoption through
`restore_preserved(source_dir, ...)`). That write is fenced to the same
grant and account: the live store must still hold the grant the snapshot
copied, and its login artifact must still name the bound account. So it
cannot create an A/B mismatch itself. But it trusts the binding, and a
wrong binding would be carried forward by renewal. This is one more
reason the binding must come from the re-fetch.
